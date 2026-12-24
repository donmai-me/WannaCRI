import os.path
import shutil
import subprocess
import typing
from typing import Generator, Optional, List, Callable
import struct
from .protocols import UsmAudio
from ..page import UsmPage
from ..types import ElementType
from collections import OrderedDict
from .tools import create_audio_header_page, create_audio_crid_page, AUDIO_CODEC
from pathlib import Path
import math


class GenericAudio(UsmAudio):
    """Generic audios container used for storing audios
    channels in Usm files. Use other containers when creating
    USMs from audios files."""

    def __init__(
        self,
        stream_factory: Callable[[], Generator[bytes, None, None]],
        crid_page: Optional[UsmPage] = None,
        header_page: Optional[UsmPage] = None,
        length: int = 0,
        channel_number: int = 0,
        metadata_pages: Optional[List[UsmPage]] = None,
    ):
        self._stream_factory = stream_factory
        self._crid_page = crid_page
        self._header_page = header_page
        self._length = length
        self._channel_number = channel_number
        self._metadata_pages = metadata_pages


class ADX(UsmAudio):
    """CRI ADX audio container for creating USM audio tracks."""

    def __init__(
        self,
        filepath: str,
        channel_number: int = 0,
        format_version: int = 0,
        frames_per_chunk: int = 50,
    ):
        with open(filepath, "rb") as f:
            raw_hdr = f.read(0x14)
        if len(raw_hdr) < 0x14:
            raise ValueError("File is too small to be a valid ADX file.")

        magic, copyright_offset = struct.unpack_from(">HH", raw_hdr, 0x00)
        if magic != 0x8000:
            raise ValueError(f"Invalid ADX signature: 0x{magic:04X}")

        encoding_type = raw_hdr[0x04]
        block_size = raw_hdr[0x05]
        bits_per_sample = raw_hdr[0x06]
        num_channels = raw_hdr[0x07]
        sample_rate, total_samples = struct.unpack_from(">II", raw_hdr, 0x08)
        header_size = copyright_offset + 4

        if encoding_type != 3 or bits_per_sample != 4 or num_channels == 0 or sample_rate == 0:
            raise ValueError(
                f"Unsupported ADX format: type={encoding_type}, bps={bits_per_sample}, "
                f"channels={num_channels}, sample_rate={sample_rate}"
            )
        if block_size <= 0 or frames_per_chunk <= 0:
            raise ValueError(f"Invalid ADX block_size={block_size} or frames_per_chunk={frames_per_chunk}")

        filesize = os.path.getsize(filepath)
        if header_size < 0x14 or header_size > filesize:
            raise ValueError(f"Invalid ADX header_size={header_size} for filesize={filesize}")
        data_size = max(0, filesize - header_size)
        packet_size = frames_per_chunk * block_size * num_channels
        num_data_chunks = (data_size + packet_size - 1) // packet_size if packet_size > 0 else 0
        duration_seconds = total_samples / sample_rate
        avbps = int(filesize * 8 / duration_seconds) if duration_seconds > 0 else 0

        self._crid_page = create_audio_crid_page(
            Path(filepath).name,
            filesize,
            format_version,
            channel_number,
            0x6CD4,
            avbps,
        )

        self._header_page = create_audio_header_page(
            AUDIO_CODEC.ADX,
            sample_rate,
            num_channels,
            0,
            0,
            0x6CD4,
        )
        self._header_page.update("total_samples", ElementType.U32, total_samples)

        self._filepath = filepath
        self._header_size = header_size
        self._packet_size = packet_size

        def make_stream_factory(
            path: str, hdr_size: int, pkt_size: int
        ) -> Callable[[], Generator[bytes, None, None]]:
            def stream_factory() -> Generator[bytes, None, None]:
                with open(path, "rb") as audio_file:
                    yield audio_file.read(hdr_size)
                    while True:
                        blk = audio_file.read(pkt_size)
                        if not blk:
                            break
                        yield blk

            return stream_factory

        self._stream_factory = make_stream_factory(filepath, self._header_size, self._packet_size)
        self._length = 1 + num_data_chunks
        self._channel_number = channel_number
        self._metadata_pages = None


class HCA(UsmAudio):
    def __init__(
            self,
            filepath: str,
            channel_number: int = 1,
            format_version: int = 0
    ):

        metadata = self._get_metadata(filepath)
        filesize = os.path.getsize(filepath)
        header_size = metadata["HCAHeader"]["HeaderSize"][0]
        frame_count = metadata["FormatHeader"]["FrameCount"][0]
        frame_size = metadata["CompHeader"]["FrameSize"][0]
        sample_rate = metadata["FormatHeader"]["SampleRate"][0]
        duration_seconds = (frame_count * 1024) / sample_rate if sample_rate else 0
        # Fixed buffer size observed across USM audio streams (0x6CD4 = 27860)
        minbuf = 0x6CD4
        avbps = int(filesize * 8 / duration_seconds) if duration_seconds > 0 else 0

        with open(filepath, "rb") as f:
            hca_header_bytes = f.read(header_size)

        audio_header_page = UsmPage("AUDIO_HEADER")
        audio_header_page.update("hca_header", ElementType.BYTES, hca_header_bytes)

        self._crid_page = create_audio_crid_page(
            Path(filepath).name,
            filesize,
            format_version,
            channel_number,
            minbuf,
            avbps
        )

        self._header_page = create_audio_header_page(
            AUDIO_CODEC.HCA,
            sample_rate,
            metadata["FormatHeader"]["ChannelCount"][0],
            1,  # HCA has 1 metadata chunk (AUDIO_HEADER)
            256,  # Updated to exact chunk size during muxing
            0x6CD4,
        )

        # Store filepath and metadata for replayable streams
        self._filepath = filepath
        self._header_size = header_size
        self._frame_count = frame_count
        self._frame_size = frame_size

        # Create a factory function that can be called multiple times
        # to generate fresh streams. Factories must be side-effect free
        # and reopen their sources each time.
        def make_stream_factory(
            path: str, header_size: int, frame_count: int, frame_size: int
        ) -> Callable[[], Generator[bytes, None, None]]:
            def stream_factory() -> Generator[bytes, None, None]:
                """Factory that returns a fresh generator each time it's called.
                Opens the file on demand and iterates frames using cached descriptors."""
                audio_file = open(path, "rb")
                try:
                    yield audio_file.read(header_size)
                    for _ in range(frame_count):
                        yield audio_file.read(frame_size)
                finally:
                    audio_file.close()

            return stream_factory

        self._stream_factory = make_stream_factory(
            filepath, self._header_size, self._frame_count, self._frame_size
        )
        self._length = frame_count + 1
        self._channel_number = channel_number
        self._metadata_pages = [audio_header_page]

    def _get_metadata(self, filepath: str):
        metadata_blocks = [HCAHeader, FormatHeader, CompHeader]
        metadata = {}
        seek = 0
        with open(filepath, "rb") as f:
            while metadata_blocks:
                raw_id = f.read(4)
                if len(raw_id) < 4:
                    raise ValueError(f"Not a valid HCA file (unexpected EOF): {filepath}")
                f.seek(seek)
                matched = False
                for block in metadata_blocks:
                    if block.ID == raw_id:
                        data = f.read(block.size())
                        if len(data) < block.size():
                            raise ValueError(f"Truncated HCA header block {raw_id!r} in {filepath}")
                        metadata[block.__name__] = block.unpack(data)
                        seek += block.size()
                        metadata_blocks.remove(block)
                        matched = True
                        break
                if not matched:
                    raise ValueError(f"Not a valid HCA file (unexpected block {raw_id!r}): {filepath}")
        return metadata

    def _get_metadata_chunk_id(self, file: typing.IO):
        format_string = ">cccc"
        size = struct.calcsize(format_string)
        data = struct.unpack(format_string, file.read(size))
        return b"".join(data)


class ClassStruct:
    FORMAT: OrderedDict = OrderedDict()
    CONVERT_TYPES = {}
    @classmethod
    def unpack(cls, string: bytes) -> dict:
        values = {}
        start = 0
        for key, value in cls.FORMAT.items():
            size = struct.calcsize(value)
            values[key] = struct.unpack(value, string[start: start+size])
            start += size
        for key, value in cls.CONVERT_TYPES.items():
            data = bytearray(b"".join(values[key]))
            # doesn't take endianness into account, could break things
            while len(data) % 4 != 0:
                data.insert(0, 0)
            values[key] = struct.unpack(value, data)
        return values

    @classmethod
    def pack(cls, values: dict) -> bytes:
        byte_values = []
        for key, value in cls.FORMAT.items():
            try:
                data = values[key]
            except KeyError:
                raise Exception(f"Key {key} missing in pack dictionary")
            byte_values.append(struct.pack(value, data))
        return b"".join(byte_values)

    @classmethod
    def size(cls):
        return sum([struct.calcsize(value) for value in cls.FORMAT.values()])



class HCAHeader(ClassStruct):
    ID = b'HCA\x00'
    FORMAT = OrderedDict((
        ("Signature", ">cccc"),
        ("VersionMajor", ">B"),
        ("VersionMinor", ">B"),
        ("HeaderSize", ">H"),
    ))


# Only unpacks, does not pack correctly
class FormatHeader(ClassStruct):
    ID = b'fmt\x00'
    FORMAT = OrderedDict((
        ("Signature", ">cccc"),
        ("ChannelCount", ">c"), # 8 bit integer
        ("SampleRate", ">ccc"), # 24 bit integer
        ("FrameCount", ">I"),
        ("InsertedSamples", ">H"),
        ("AppendedSamples", ">H"),
    ))
    CONVERT_TYPES = {
        "ChannelCount": ">I",
        "SampleRate": ">I"
    }

class CompHeader(ClassStruct):
    ID = b"comp"
    FORMAT = OrderedDict((
        ("Signature", ">cccc"),
        ("FrameSize", ">H"),
        ("MinResolution", ">b"),
        ("MaxResolution", ">b"),
        ("TrackCount", ">b"),
        ("ChannelConfig", ">b"),
        ("TotalBandCount", ">B"),
        ("BaseBandCount", ">B"),
        ("StereoBandCount", ">B"),
        ("BandsPerHfrGroup", ">B"),
        ("reserved1", ">b"),
        ("reserved2", ">b"),
    ))


def encode_audio_with_vgaudio(
    input_wav: str,
    output_path: str,
    vgaudio_path: Optional[str] = None,
    key: Optional[int] = None,
    bitrate: Optional[int] = None,
    hca_quality: Optional[str] = None,
) -> str:
    """Encode a WAV file to HCA or ADX using an external VGAudioCli executable.

    The target codec is inferred by VGAudioCli from output_path's extension
    (.hca or .adx).
    """
    exe = vgaudio_path or shutil.which("VGAudioCli") or shutil.which("vgaudio")
    if exe is None:
        raise FileNotFoundError(
            "VGAudioCli executable not found in PATH. "
            "Pass vgaudio_path or install VGAudioCli to encode WAV to HCA/ADX."
        )

    cmd = [exe, "-i", input_wav, "-o", output_path]
    if key is not None:
        cmd.extend(["--keycode", str(key)])
    if bitrate is not None:
        cmd.extend(["--bitrate", str(bitrate)])
    if hca_quality is not None:
        cmd.extend(["--hcaquality", hca_quality])

    subprocess.run(cmd, check=True)
    return output_path
