from __future__ import annotations

import json
import math
import os
import logging
import pathlib
import struct
import threading
from collections import defaultdict
from dataclasses import dataclass
from typing import List, Optional, Union, Tuple, Dict, Generator, IO, Any

from .tools import (
    generate_keys,
    chunk_size_and_padding,
    bytes_to_hex,
    is_usm,
    video_sink,
    audio_sink,
    slugify,
    pad_to_next_sector,
)
from .types import ChunkType, PayloadType, ElementType, OpMode
from .page import UsmPage, keyframes_from_seek_pages
from .chunk import UsmChunk
from .media import GenericVideo, GenericAudio, UsmVideo, UsmAudio


@dataclass
class UsmChannel:
    """Intermediate class for holding information on a UsmVideo
    and UsmAudio from a parsed Usm."""

    stream: List[Tuple[int, int]]
    header: UsmPage
    metadata: Optional[List[UsmPage]] = None


@dataclass
class UsmSubtitle:
    """Parsed entry from an @SBT STREAM chunk."""

    channel_id: int
    time_unit: int
    start_time: int
    duration: int
    text: str


@dataclass
class UsmCuePoint:
    """Parsed entry from a @CUE METADATA (CUEPOINT_INFO) table."""

    name: str
    time: int
    cue_type: int
    parameter: bytes


class Usm:
    def __init__(
        self,
        videos: List[UsmVideo],
        audios: Optional[List[UsmAudio]] = None,
        alphas: Optional[List[UsmVideo]] = None,
        key: Optional[int] = None,
        usm_crid: Optional[UsmPage] = None,
        version: Optional[int] = None,
        subtitles: Optional[List[UsmSubtitle]] = None,
        cue_points: Optional[List[UsmCuePoint]] = None,
        file_handle: Optional[IO] = None,
    ) -> None:
        if len(videos) == 0:
            raise ValueError("No video given.")

        if audios is None:
            self.audios = []
        else:
            self.audios = audios
            self.audios.sort()

        if alphas is None:
            self.alphas = []
        else:
            self.alphas = alphas
            for alp in self.alphas:
                alp.is_alpha = True
            self.alphas.sort()

        self.version = version
        self.videos = videos
        self.videos.sort()

        self._usm_crid = usm_crid
        self._max_packet_size = 1
        self._minbuf = 0
        self._file = file_handle
        self.subtitles: List[UsmSubtitle] = subtitles if subtitles is not None else []
        self.cue_points: List[UsmCuePoint] = cue_points if cue_points is not None else []

        logging.info(
            "Initialising USM",
            extra={
                "version": self.version,
                "is_key_given": key is not None,
                "is_usm_crid_given": usm_crid is not None,
                "num_videos": len(self.videos),
                "num_audios": len(self.audios),
                "num_alphas": len(self.alphas),
            },
        )

        self.max_frame = 0
        for vid in self.videos:
            self.max_frame = max(self.max_frame, len(vid))

        for alp in self.alphas:
            self.max_frame = max(self.max_frame, len(alp))

        for aud in self.audios:
            self.max_frame = max(self.max_frame, len(aud))

        if key is None:
            self.video_key: Optional[bytes] = None
            self.audio_key: Optional[bytes] = None
        else:
            self.video_key, self.audio_key = generate_keys(key)

    def close(self) -> None:
        """Close the underlying file handle if this Usm was opened from disk."""
        if self._file is not None:
            self._file.close()
            self._file = None

    @property
    def filename(self) -> str:
        if self._usm_crid is not None:
            crid_filename = self._usm_crid.get("filename")
            if crid_filename is not None:
                assert isinstance(crid_filename.val, str)
                return crid_filename.val.split("/")[-1]

        video_filename = self.videos[0].crid_page.get("filename")
        assert video_filename is not None and isinstance(video_filename.val, str)
        return video_filename.val.split("/")[-1].split(".")[0] + ".usm"

    def usm_crid_page(self, size_after_crid_part: Optional[int] = None) -> UsmPage:
        if self._usm_crid is not None:
            return self._usm_crid

        if size_after_crid_part is None:
            raise ValueError("Size after crid part not given.")

        crid = UsmPage("CRIUSF_DIR_STREAM")
        if self.version is not None:
            crid.update("fmtver", ElementType.I32, self.version)

        crid.update("filename", ElementType.STRING, self.filename)
        crid.update("filesize", ElementType.I32, 0x800 + size_after_crid_part)
        crid.update("datasize", ElementType.I32, 0)
        crid.update("stmid", ElementType.I32, 0)
        crid.update("chno", ElementType.I16, -1)
        crid.update("minchk", ElementType.I16, 1)

        if self._minbuf > 0:
            minbuf = self._minbuf
        else:
            minbuf = round(self._max_packet_size * 1.98746)
            minbuf += 0x10 - (minbuf % 0x10) if minbuf % 0x10 != 0 else 0
        crid.update("minbuf", ElementType.I32, minbuf)

        bitrate = 0
        for video in self.videos:
            bitrate += int(video.crid_page["avbps"].val)

        for alpha in self.alphas:
            bitrate += int(alpha.crid_page["avbps"].val)

        for audio in self.audios:
            bitrate += int(audio.crid_page["avbps"].val)

        crid.update("avbps", ElementType.I32, bitrate)

        return crid

    @classmethod
    def open(
        cls,
        filepath: Union[str, pathlib.Path],
        key: Optional[int] = None,
        encoding: str = "UTF-8",
    ) -> Usm:
        filesize = os.path.getsize(filepath)
        if filesize <= 0x20:
            raise ValueError(f"File {filepath} too small.")

        usmfile = open(filepath, "rb")
        filename = os.path.basename(filepath)
        logging.info(
            "Loading USM from file.",
            extra={
                "usm_name": filename,
                "size": filesize,
                "encoding": encoding,
                "is_key_given": key is not None,
            },
        )

        signature = usmfile.read(4)

        if not is_usm(signature):
            raise ValueError(f"Invalid file signature: {bytes_to_hex(signature)}")

        crids, video_channels, audio_channels, alpha_channels, subtitles, cue_points = _process_chunks_full(
            usmfile, filesize, encoding
        )

        # We don't need a mutex because of the GIL, but it feels dirty without one
        usmmutex = threading.Lock()
        videos = []
        audios = []
        alphas = []
        version: Optional[int] = None
        for channel_number, video_channel in video_channels.items():
            crid = [
                page
                for page in crids
                if (chno := page.get("chno")) is not None
                and chno.val == channel_number
                and (stmid := page.get("stmid")) is not None
                and stmid.val == 0x40534656  # @SFV
            ]

            if len(crid) == 0:
                raise ValueError(f"No crid page found for video ch {channel_number}.")
            if channel_number == 0:
                video_fmtver = crid[0].get("fmtver")
                if video_fmtver is not None and isinstance(video_fmtver.val, int):
                    version = video_fmtver.val

            # Create a factory that can replay the video stream
            def make_video_factory(usmfile, usmmutex, stream, keyframes):
                def video_factory():
                    return video_sink(usmfile, usmmutex, stream, keyframes)
                return video_factory

            videos.append(
                GenericVideo(
                    stream_factory=make_video_factory(
                        usmfile,
                        usmmutex,
                        video_channel.stream,
                        keyframes_from_seek_pages(video_channel.metadata),
                    ),
                    crid_page=crid[0],
                    header_page=video_channel.header,
                    metadata_pages=video_channel.metadata,
                    length=len(video_channel.stream),
                    channel_number=channel_number,
                )
            )

        for channel_number, audio_channel in audio_channels.items():
            crid = [
                page
                for page in crids
                if (chno := page.get("chno")) is not None
                and chno.val == channel_number
                and (stmid := page.get("stmid")) is not None
                and stmid.val == 0x40534641  # @SFA
            ]

            if len(crid) == 0:
                raise ValueError(f"No crid page found for audio ch {channel_number}.")

            # Create a factory that can replay the audio stream
            def make_audio_factory(usmfile, usmmutex, stream):
                def audio_factory():
                    return audio_sink(usmfile, usmmutex, stream)
                return audio_factory

            audios.append(
                GenericAudio(
                    stream_factory=make_audio_factory(
                        usmfile,
                        usmmutex,
                        audio_channel.stream,
                    ),
                    crid_page=crid[0],
                    header_page=audio_channel.header,
                    metadata_pages=audio_channel.metadata,
                    length=len(audio_channel.stream),
                    channel_number=channel_number,
                )
            )

        for channel_number, alpha_channel in alpha_channels.items():
            crid = [
                page
                for page in crids
                if (chno := page.get("chno")) is not None
                and chno.val == channel_number
                and (stmid := page.get("stmid")) is not None
                and stmid.val == 0x40414C50
            ]

            if len(crid) == 0:
                raise ValueError(f"No crid page found for alpha ch {channel_number}")

            # Create a factory that can replay the alpha video stream
            def make_alpha_factory(usmfile, usmmutex, stream, keyframes):
                def alpha_factory():
                    return video_sink(usmfile, usmmutex, stream, keyframes)
                return alpha_factory

            alphas.append(
                GenericVideo(
                    stream_factory=make_alpha_factory(
                        usmfile,
                        usmmutex,
                        alpha_channel.stream,
                        keyframes_from_seek_pages(alpha_channel.metadata),
                    ),
                    crid_page=crid[0],
                    header_page=alpha_channel.header,
                    metadata_pages=alpha_channel.metadata,
                    length=len(alpha_channel.stream),
                    channel_number=channel_number,
                    is_alpha=True,
                )
            )

        usm_crid = [
            page
            for page in crids
            if (chno := page.get("chno")) is not None and chno.val == -1
        ]
        if len(usm_crid) == 0:
            raise ValueError("No usm crid page found.")

        return cls(
            version=version,
            videos=videos,
            audios=audios,
            alphas=alphas,
            key=key,
            usm_crid=usm_crid[0],
            subtitles=subtitles,
            cue_points=cue_points,
            file_handle=usmfile,
        )

    @staticmethod
    def _page_to_dict(page: UsmPage) -> Dict[str, Any]:
        """Convert a UsmPage to a JSON-serializable dictionary."""
        entries = {}
        for key, element in page.dict.items():
            value = element.val
            if isinstance(value, (bytes, bytearray)):
                value = value.hex()
            elif isinstance(value, tuple) and len(value) == 1:
                value = value[0]
            entries[key] = {"type": element.type.name, "value": value}
        return {"name": page.name, "entries": entries}

    def demux(
        self,
        path: str,
        save_video: bool = True,
        save_audio: bool = True,
        save_alpha: bool = True,
        save_pages: bool = False,
        folder_name: Optional[str] = None,
    ) -> Tuple[List[str], List[str]]:
        """Saves all videos, audios, alpha videos, pages (depending on configuration) of a Usm."""
        if folder_name is None:
            folder_name = self.filename

        folder_name = slugify(folder_name, allow_unicode=True)
        output = os.path.join(path, folder_name)
        if os.path.exists(output) and os.path.isfile(output):
            raise FileExistsError

        os.makedirs(output, exist_ok=True)

        videos = []
        audios = []
        alphas = []

        def save(usm_array, output_array, name, key):
            if len(usm_array) == 0:
                return

            logging.info(f"Saving {name}")
            mode = OpMode.NONE if key is None else OpMode.DECRYPT
            sub_output = os.path.join(output, name)
            if not os.path.exists(sub_output):
                os.mkdir(sub_output)

            for item in usm_array:
                item_key = key
                item_mode = mode
                if name == "audios" and _is_hca_audio(item):
                    item_key = None
                    item_mode = OpMode.NONE
                strip_prime_prefix = (
                    name in ("videos", "alphas")
                    and (mc := item.header_page.get("mpeg_codec")) is not None
                    and mc.val == 1
                )
                zero_prefix = bytes(0x40)
                out_name = _demux_filename(item, is_audio=(name == "audios"))
                filename = os.path.join(sub_output, out_name)
                with open(filename, "wb") as f:
                    for packet in item.stream(item_mode, item_key):
                        data = packet if type(packet) is not tuple else packet[0]
                        if strip_prime_prefix and len(data) >= 0x40 and data[:0x40] == zero_prefix:
                            data = data[0x40:]
                        f.write(data)

                output_array.append(filename)

        if save_video:
            save(self.videos, videos, "videos", self.video_key)

        if save_audio:
            save(self.audios, audios, "audios", self.audio_key)

        if save_alpha:
            save(self.alphas, alphas, "alphas", self.video_key)

        if save_pages:
            logging.info("Saving pages")
            pages_output = os.path.join(output, "pages")
            os.makedirs(pages_output, exist_ok=True)

            # Save USM-level CRID page
            usm_pages_dir = os.path.join(pages_output, "usm")
            os.makedirs(usm_pages_dir, exist_ok=True)
            usm_crid_dict = self._page_to_dict(self._usm_crid)
            with open(os.path.join(usm_pages_dir, "crid.json"), "w", encoding="utf-8") as f:
                json.dump(usm_crid_dict, f, indent=2, ensure_ascii=False)

            # Save video pages
            if len(self.videos) > 0:
                videos_pages_dir = os.path.join(pages_output, "videos")
                os.makedirs(videos_pages_dir, exist_ok=True)
                for i, video in enumerate(self.videos):
                    channel_dir = os.path.join(videos_pages_dir, f"channel_{video.channel_number:03d}")
                    os.makedirs(channel_dir, exist_ok=True)

                    # Save CRID page
                    crid_dict = self._page_to_dict(video.crid_page)
                    with open(os.path.join(channel_dir, "crid.json"), "w", encoding="utf-8") as f:
                        json.dump(crid_dict, f, indent=2, ensure_ascii=False)

                    # Save header page
                    header_dict = self._page_to_dict(video.header_page)
                    with open(os.path.join(channel_dir, "header.json"), "w", encoding="utf-8") as f:
                        json.dump(header_dict, f, indent=2, ensure_ascii=False)

                    # Save metadata pages if present
                    if video.metadata_pages is not None and len(video.metadata_pages) > 0:
                        for j, metadata_page in enumerate(video.metadata_pages):
                            metadata_dict = self._page_to_dict(metadata_page)
                            metadata_filename = os.path.join(channel_dir, f"metadata_{j:03d}.json")
                            with open(metadata_filename, "w", encoding="utf-8") as f:
                                json.dump(metadata_dict, f, indent=2, ensure_ascii=False)

            # Save audio pages
            if len(self.audios) > 0:
                audios_pages_dir = os.path.join(pages_output, "audios")
                os.makedirs(audios_pages_dir, exist_ok=True)
                for i, audio in enumerate(self.audios):
                    channel_dir = os.path.join(audios_pages_dir, f"channel_{audio.channel_number:03d}")
                    os.makedirs(channel_dir, exist_ok=True)

                    # Save CRID page
                    crid_dict = self._page_to_dict(audio.crid_page)
                    with open(os.path.join(channel_dir, "crid.json"), "w", encoding="utf-8") as f:
                        json.dump(crid_dict, f, indent=2, ensure_ascii=False)

                    # Save header page
                    header_dict = self._page_to_dict(audio.header_page)
                    with open(os.path.join(channel_dir, "header.json"), "w", encoding="utf-8") as f:
                        json.dump(header_dict, f, indent=2, ensure_ascii=False)

                    # Save metadata pages if present
                    if audio.metadata_pages is not None and len(audio.metadata_pages) > 0:
                        for j, metadata_page in enumerate(audio.metadata_pages):
                            metadata_dict = self._page_to_dict(metadata_page)
                            metadata_filename = os.path.join(channel_dir, f"metadata_{j:03d}.json")
                            with open(metadata_filename, "w", encoding="utf-8") as f:
                                json.dump(metadata_dict, f, indent=2, ensure_ascii=False)

            # Save alpha pages
            if len(self.alphas) > 0:
                alphas_pages_dir = os.path.join(pages_output, "alphas")
                os.makedirs(alphas_pages_dir, exist_ok=True)
                for i, alpha in enumerate(self.alphas):
                    channel_dir = os.path.join(alphas_pages_dir, f"channel_{alpha.channel_number:03d}")
                    os.makedirs(channel_dir, exist_ok=True)

                    # Save CRID page
                    crid_dict = self._page_to_dict(alpha.crid_page)
                    with open(os.path.join(channel_dir, "crid.json"), "w", encoding="utf-8") as f:
                        json.dump(crid_dict, f, indent=2, ensure_ascii=False)

                    # Save header page
                    header_dict = self._page_to_dict(alpha.header_page)
                    with open(os.path.join(channel_dir, "header.json"), "w", encoding="utf-8") as f:
                        json.dump(header_dict, f, indent=2, ensure_ascii=False)

                    # Save metadata pages if present
                    if alpha.metadata_pages is not None and len(alpha.metadata_pages) > 0:
                        for j, metadata_page in enumerate(alpha.metadata_pages):
                            metadata_dict = self._page_to_dict(metadata_page)
                            metadata_filename = os.path.join(channel_dir, f"metadata_{j:03d}.json")
                            with open(metadata_filename, "w", encoding="utf-8") as f:
                                json.dump(metadata_dict, f, indent=2, ensure_ascii=False)

            if self.subtitles:
                subs_out = [
                    {
                        "channel_id": s.channel_id,
                        "time_unit": s.time_unit,
                        "start_time": s.start_time,
                        "duration": s.duration,
                        "text": s.text,
                    }
                    for s in self.subtitles
                ]
                with open(os.path.join(pages_output, "subtitles.json"), "w", encoding="utf-8") as f:
                    json.dump(subs_out, f, indent=2, ensure_ascii=False)

            if self.cue_points:
                cues_out = [
                    {
                        "name": c.name,
                        "time": c.time,
                        "cue_type": c.cue_type,
                        "parameter": c.parameter.hex(),
                    }
                    for c in self.cue_points
                ]
                with open(os.path.join(pages_output, "cue_points.json"), "w", encoding="utf-8") as f:
                    json.dump(cues_out, f, indent=2, ensure_ascii=False)

        return videos, audios

    def _generate_prestream_chunks(
        self,
        stream_filesize: int,
        keyframe_index_and_offsets: dict,
        encoding: str,
    ) -> Generator[UsmChunk, None, None]:
        header_metadata_chunks = []
        header_metadata_size = 0
        for chunk, position in _generate_header_metadata_chunks(
            self.videos, self.audios, keyframe_index_and_offsets, encoding, self.alphas
        ):
            header_metadata_chunks.append(chunk)
            header_metadata_size = position

        if self.subtitles:
            sbt_crid, sbt_hdr, sbt_chunks = _subtitle_header_and_crid(self.subtitles, encoding, self.version)
            # Prepend @SBT HEADER and HEADER END sizes into header_metadata_size
            def pad_to_0x40(size: int) -> int:
                rem = size % 0x40
                return 0x40 - rem if rem != 0 else 0
            sbt_hdr_chunk = UsmChunk(
                chunk_type=ChunkType.SUBTITLE,
                payload_type=PayloadType.HEADER,
                payload=[sbt_hdr],
                padding=pad_to_0x40,
                channel_number=0,
                encoding=encoding,
            )
            sbt_hdr_end = UsmChunk(
                chunk_type=ChunkType.SUBTITLE,
                payload_type=PayloadType.SECTION_END,
                payload=b"#HEADER END     ===============\x00",
                padding=0,
                channel_number=0,
                encoding=encoding,
            )
            sbt_pre_size = len(sbt_hdr_chunk) + len(sbt_hdr_end)
            header_metadata_size += sbt_pre_size
            sbt_stream_total = sum(len(c) for c in sbt_chunks)
        else:
            sbt_crid = None
            sbt_hdr_chunk = None
            sbt_hdr_end = None
            sbt_pre_size = 0
            sbt_stream_total = 0

        usm_crid_page = self.usm_crid_page(
            header_metadata_size + stream_filesize
        )
        pages = [usm_crid_page]
        for video in self.videos:
            pages.append(video.crid_page)

        for alpha in self.alphas:
            pages.append(alpha.crid_page)

        for audio in self.audios:
            pages.append(audio.crid_page)

        if sbt_crid is not None:
            pages.append(sbt_crid)

        yield UsmChunk(
            chunk_type=ChunkType.INFO,
            payload_type=PayloadType.HEADER,
            payload=pages,
            padding=pad_to_next_sector(position=0),
            encoding=encoding,
        )

        # Shift VIDEO_SEEKINFO ofs_byte if @SBT header chunks were inserted before stream
        if sbt_pre_size > 0:
            for chunk in header_metadata_chunks:
                if chunk.payload_type == PayloadType.METADATA and isinstance(chunk.payload, list):
                    for page in chunk.payload:
                        if page.name == "VIDEO_SEEKINFO":
                            page.update("ofs_byte", ElementType.I64, page["ofs_byte"].val + sbt_pre_size)

        # Insert @SBT HEADER right after other HEADER chunks and HEADER END right after other HEADER END chunks
        inserted_hdr = False
        inserted_end = False
        for chunk in header_metadata_chunks:
            if sbt_hdr_chunk is not None and not inserted_hdr and chunk.payload_type == PayloadType.SECTION_END:
                yield sbt_hdr_chunk
                inserted_hdr = True
            if sbt_hdr_end is not None and not inserted_end and chunk.payload_type == PayloadType.METADATA:
                yield sbt_hdr_end
                inserted_end = True
            yield chunk
        if sbt_hdr_chunk is not None and not inserted_hdr:
            yield sbt_hdr_chunk
        if sbt_hdr_end is not None and not inserted_end:
            yield sbt_hdr_end

    def chunks(
        self, mode: OpMode = OpMode.NONE, encoding: str = "UTF-8"
    ) -> Generator[UsmChunk, None, None]:
        sbt_chunks = []
        if self.subtitles:
            _, _, sbt_chunks = _subtitle_header_and_crid(self.subtitles, encoding, self.version)

        # Collect statistics in first pass without buffering
        stats = collect_mux_stats(
            self.max_frame,
            self.videos,
            self.audios,
            mode,
            self.video_key,
            self.audio_key,
            self.alphas,
            sbt_chunks,
        )
        self._max_packet_size = stats.max_chunk
        self._minbuf = stats.minbuf

        # Generate prestream chunks (header, metadata, etc.)
        for chunk in self._generate_prestream_chunks(
            stream_filesize=stats.total_size,
            keyframe_index_and_offsets=stats.keyframes,
            encoding=encoding,
        ):
            yield chunk

        # Stream chunks directly without buffering to disk
        for chunk in iter_mux_stream(
            self.max_frame,
            self.videos,
            self.audios,
            mode,
            self.video_key,
            self.audio_key,
            self.alphas,
            sbt_chunks,
        ):
            yield chunk

    def stream(
        self, mode: OpMode = OpMode.NONE, encoding: str = "UTF-8"
    ) -> Generator[bytes, None, None]:
        sbt_chunks = []
        if self.subtitles:
            _, _, sbt_chunks = _subtitle_header_and_crid(self.subtitles, encoding, self.version)

        # Collect statistics in first pass without buffering
        stats = collect_mux_stats(
            self.max_frame,
            self.videos,
            self.audios,
            mode,
            self.video_key,
            self.audio_key,
            self.alphas,
            sbt_chunks,
        )
        self._max_packet_size = stats.max_chunk
        self._minbuf = stats.minbuf

        # Generate prestream chunks (header, metadata, etc.) and yield their bytes
        for chunk in self._generate_prestream_chunks(
            stream_filesize=stats.total_size,
            keyframe_index_and_offsets=stats.keyframes,
            encoding=encoding,
        ):
            yield chunk.pack()

        # Stream chunks directly and yield their packed bytes
        for chunk in iter_mux_stream(
            self.max_frame,
            self.videos,
            self.audios,
            mode,
            self.video_key,
            self.audio_key,
            self.alphas,
            sbt_chunks,
        ):
            yield chunk.pack()


def pack_subtitle_chunk(sub: UsmSubtitle, encoding: str = "UTF-8") -> UsmChunk:
    """Pack a UsmSubtitle into an @SBT STREAM UsmChunk."""
    raw_text = sub.text.encode(encoding) + b"\x00\x00"
    payload = struct.pack(
        "<IIIII", sub.channel_id, sub.time_unit, sub.start_time, sub.duration, len(raw_text)
    ) + raw_text
    pad = (0x20 - ((0x20 + len(payload)) % 0x20)) % 0x20
    return UsmChunk(
        chunk_type=ChunkType.SUBTITLE,
        payload_type=PayloadType.STREAM,
        payload=payload,
        frame_rate=sub.time_unit,
        frame_time=sub.start_time,
        padding=pad,
        channel_number=0,
        encoding=encoding,
    )


def _subtitle_header_and_crid(
    subtitles: List[UsmSubtitle], encoding: str = "UTF-8", version: Optional[int] = None
) -> Tuple[UsmPage, UsmPage, List[UsmChunk]]:
    """Build CRIUSF_DIR_STREAM, SUBTITLE_HDRINFO, and @SBT STREAM chunks."""
    sbt_chunks = [pack_subtitle_chunk(s, encoding) for s in sorted(subtitles, key=lambda x: (x.start_time, x.channel_id))]
    max_text_bytes = max(len(s.text.encode(encoding)) + 2 for s in subtitles)
    total_payload_bytes = sum(len(c.payload) for c in sbt_chunks)
    num_channels = len({s.channel_id for s in subtitles})
    time_unit = subtitles[0].time_unit if subtitles else 1000
    total_time = max(s.start_time + s.duration for s in subtitles)

    crid = UsmPage("CRIUSF_DIR_STREAM")
    if version is not None:
        crid.update("fmtver", ElementType.I32, version)
    crid.update("filename", ElementType.STRING, "subtitles.txt")
    crid.update("filesize", ElementType.I32, total_payload_bytes)
    crid.update("datasize", ElementType.I32, 0)
    crid.update("stmid", ElementType.I32, 0x40534254)  # @SBT
    crid.update("chno", ElementType.I16, 0)
    crid.update("minchk", ElementType.I16, 1)
    crid.update("minbuf", ElementType.I32, max_text_bytes >> 1)
    crid.update("avbps", ElementType.I32, 0)

    hdr = UsmPage("SUBTITLE_HDRINFO")
    hdr.update("time_unit", ElementType.I32, time_unit)
    hdr.update("total_time", ElementType.I32, total_time)
    hdr.update("num_channels", ElementType.I8, num_channels)
    hdr.update("content_xsize", ElementType.I32, max_text_bytes)
    hdr.update("ixsize", ElementType.I32, 0)

    sbt_chunks.append(
        UsmChunk(
            chunk_type=ChunkType.SUBTITLE,
            payload_type=PayloadType.SECTION_END,
            payload=b"#CONTENTS END   ===============\x00",
            frame_rate=30,
            padding=0,
            channel_number=0,
            encoding=encoding,
        )
    )
    return crid, hdr, sbt_chunks


def _demux_filename(item: Union[UsmVideo, UsmAudio], is_audio: bool) -> str:
    """Return output filename with extension matching the actual stream codec."""
    base = item.filename
    stem, _ = os.path.splitext(base)
    if is_audio:
        codec_el = item.header_page.get("audio_codec")
        codec = codec_el.val if codec_el is not None else 2  # legacy USMs use ADX
        ext_map = {1: ".wav", 2: ".adx", 3: ".ahx", 4: ".hca"}
        ext = ext_map.get(codec)
    else:
        codec_el = item.header_page.get("mpeg_codec")
        codec = codec_el.val if codec_el is not None else None
        ext_map = {1: ".m1v", 2: ".m2v", 5: ".264", 9: ".ivf"}
        ext = ext_map.get(codec)
    return f"{stem}{ext}" if ext else base


def _is_hca_audio(audio: UsmAudio) -> bool:
    """Returns True if the audio track uses the HCA codec (audio_codec == 4).
    HCA packets are encrypted separately and must not use the USM audio key."""
    codec = audio.header_page.get("audio_codec")
    return codec is not None and codec.val == 4


def _chunk_helper(default_dict_ch: Dict[int, UsmChannel], chunk: UsmChunk, offset: int):
    """Helper function for _process_chunks. Fills default_dict_ch with information about
    the passed chunk and offset."""
    if chunk.payload_type == PayloadType.STREAM:
        default_dict_ch[chunk.channel_number].stream.append(
            (offset + chunk.payload_offset, len(chunk.payload))
        )
    elif chunk.payload_type == PayloadType.SECTION_END:
        logging.debug(
            f"{chunk.chunk_type} section end",
            extra={
                "payload": bytes_to_hex(chunk.payload)
                if isinstance(chunk.payload, bytes)
                else chunk.payload,
                "offset": offset,
            },
        )
    elif chunk.payload_type == PayloadType.HEADER:
        default_dict_ch[chunk.channel_number].header = chunk.payload[0]
    elif chunk.payload_type == PayloadType.METADATA:
        default_dict_ch[chunk.channel_number].metadata = chunk.payload
    else:
        raise ValueError(f"Unknown payload type: {chunk.payload_type}")


def _process_chunks_full(
    usmfile: IO,
    filesize: int,
    encoding: str,
) -> Tuple[
    List[UsmPage],
    Dict[int, UsmChannel],
    Dict[int, UsmChannel],
    Dict[int, UsmChannel],
    List[UsmSubtitle],
    List[UsmCuePoint],
]:
    """Reads all chunks in a USM file including @SBT subtitles and @CUE metadata."""
    crids: List[UsmPage] = []
    video_ch: Dict[int, UsmChannel] = defaultdict(
        lambda: UsmChannel(stream=[], header=UsmPage(""))
    )
    audio_ch: Dict[int, UsmChannel] = defaultdict(
        lambda: UsmChannel(stream=[], header=UsmPage(""))
    )
    alpha_ch: Dict[int, UsmChannel] = defaultdict(
        lambda: UsmChannel(stream=[], header=UsmPage(""))
    )
    subtitles: List[UsmSubtitle] = []
    cue_points: List[UsmCuePoint] = []

    usmfile.seek(0, 0)
    while filesize > usmfile.tell():
        # Peek to read chunk's true size and _padding.
        temp_buf = usmfile.read(0x20)
        usmfile.seek(-0x20, 1)

        chunk_size, chunk_padding = chunk_size_and_padding(temp_buf)
        offset = usmfile.tell()

        # Read chunk payload and the 0x20 byte chunk header. Then skip _padding.
        data = usmfile.read(chunk_size + 0x20)
        usmfile.seek(chunk_padding, 1)

        try:
            chunk = UsmChunk.from_bytes(data, encoding=encoding)
        except ValueError as e:
            # If in debug mode, continue gathering information about the problematic usm
            if logging.root.level <= logging.DEBUG:
                logging.error(e)
                continue
            else:
                raise

        if chunk.chunk_type is ChunkType.INFO:
            if isinstance(chunk.payload, list):
                crids.extend(chunk.payload)
            else:
                logging.warning(
                    "Received info chunk payload that's not a list",
                    extra={"payload": chunk.payload},
                )
        # Video chunk
        elif chunk.chunk_type is ChunkType.VIDEO:
            _chunk_helper(video_ch, chunk, offset)

        # Alpha chunk
        elif chunk.chunk_type is ChunkType.ALPHA:
            _chunk_helper(alpha_ch, chunk, offset)

        # Audio chunk
        elif chunk.chunk_type is ChunkType.AUDIO:
            _chunk_helper(audio_ch, chunk, offset)

        # Subtitle chunk (@SBT)
        elif chunk.chunk_type is ChunkType.SUBTITLE and chunk.payload_type == PayloadType.STREAM:
            payload = chunk.payload
            if isinstance(payload, (bytes, bytearray)) and len(payload) >= 20:
                ch_id, time_unit, start_time, duration, text_len = struct.unpack_from("<IIIII", payload, 0)
                raw_text = bytes(payload[20 : 20 + text_len]).rstrip(b"\x00")
                text = raw_text.decode(encoding, errors="replace")
                subtitles.append(
                    UsmSubtitle(
                        channel_id=ch_id,
                        time_unit=time_unit,
                        start_time=start_time,
                        duration=duration,
                        text=text,
                    )
                )

        # Cue point chunk (@CUE)
        elif chunk.chunk_type is ChunkType.CUE and chunk.payload_type == PayloadType.METADATA:
            if isinstance(chunk.payload, list):
                for page in chunk.payload:
                    raw_name = page.get("name")
                    name = (
                        bytes(raw_name.val).rstrip(b"\x00").decode(encoding, errors="replace")
                        if raw_name is not None and isinstance(raw_name.val, (bytes, bytearray))
                        else ""
                    )
                    time_el = page.get("time")
                    cue_type_el = page.get("cue_type")
                    param_el = page.get("parameter")
                    cue_points.append(
                        UsmCuePoint(
                            name=name,
                            time=time_el.val if time_el is not None else 0,
                            cue_type=cue_type_el.val if cue_type_el is not None else 0,
                            parameter=bytes(param_el.val)
                            if param_el is not None and isinstance(param_el.val, (bytes, bytearray))
                            else b"",
                        )
                    )

    return crids, video_ch, audio_ch, alpha_ch, subtitles, cue_points


def _process_chunks(
    usmfile: IO,
    filesize: int,
    encoding: str,
) -> Tuple[
    List[UsmPage], Dict[int, UsmChannel], Dict[int, UsmChannel], Dict[int, UsmChannel]
]:
    """Helper function that reads all the chunks in a USM file and returns a tuple of
    1. A list of USM pages about the contents of the USM file.
    2. A dictionary of USM video channels.
    3. A dictionary of USM audio channels.
    4. A dictionary of USM alpha video channels."""
    crids, video_ch, audio_ch, alpha_ch, _, _ = _process_chunks_full(
        usmfile, filesize, encoding
    )
    return crids, video_ch, audio_ch, alpha_ch


def _generate_header_metadata_chunks(
    videos: List[UsmVideo],
    audios: List[UsmAudio],
    keyframe_index_and_offsets: Dict[int, List[Tuple[int, int]]],
    encoding: str,
    alphas: Optional[List[UsmVideo]] = None,
) -> Generator[Tuple[UsmChunk, int], None, None]:
    alphas = alphas or []
    current_position = 0

    def pad_to_0x40(size: int) -> int:
        rem = size % 0x40
        return 0x40 - rem if rem != 0 else 0

    def metadata_pad(size: int) -> int:
        return pad_to_0x40(size)

    # ========== PROCESS METADATA CHUNKS FIRST (so header metadata_size is exact) ==========

    metadata_section_size = 0
    metadata_section_chunks_vid = []
    metadata_section_chunks_alp = []
    metadata_section_chunks_aud = []
    metadata_section_chunks_sec_end = []
    generated_seek_chunks = set()

    for video in videos:
        generated_seek = video.metadata_pages is None
        if generated_seek:
            index_and_offsets = keyframe_index_and_offsets[video.channel_number]
            metadata_pages: List[UsmPage] = []
            for index, offset in index_and_offsets:
                page = UsmPage("VIDEO_SEEKINFO")
                # ofs_byte is modified later
                page.update("ofs_byte", ElementType.I64, offset)
                page.update("ofs_frmid", ElementType.U32, index)
                page.update("num_skip", ElementType.U16, 0)
                page.update("resv", ElementType.U16, 0)
                metadata_pages.append(page)
        else:
            metadata_pages = video.metadata_pages

        chunk = UsmChunk(
            chunk_type=ChunkType.VIDEO,
            payload_type=PayloadType.METADATA,
            payload=metadata_pages,
            padding=metadata_pad,
            channel_number=video.channel_number,
            encoding=encoding,
        )
        if generated_seek:
            generated_seek_chunks.add(id(chunk))
        video.header_page.update("metadata_size", ElementType.I32, len(chunk))
        metadata_section_size += len(chunk)
        metadata_section_chunks_vid.append(chunk)

    for alpha in alphas:
        alpha.crid_page.update("stmid", ElementType.I32, 0x40414C50)  # @ALP
        alpha.header_page.update("alpha_type", ElementType.I32, 1)
        generated_seek = alpha.metadata_pages is None
        if generated_seek:
            index_and_offsets = keyframe_index_and_offsets[("alpha", alpha.channel_number)]
            metadata_pages = []
            for index, offset in index_and_offsets:
                page = UsmPage("VIDEO_SEEKINFO")
                page.update("ofs_byte", ElementType.I64, offset)
                page.update("ofs_frmid", ElementType.U32, index)
                page.update("num_skip", ElementType.U16, 0)
                page.update("resv", ElementType.U16, 0)
                metadata_pages.append(page)
        else:
            metadata_pages = alpha.metadata_pages

        chunk = UsmChunk(
            chunk_type=ChunkType.ALPHA,
            payload_type=PayloadType.METADATA,
            payload=metadata_pages,
            padding=metadata_pad,
            channel_number=alpha.channel_number,
            encoding=encoding,
        )
        if generated_seek:
            generated_seek_chunks.add(id(chunk))
        alpha.header_page.update("metadata_size", ElementType.I32, len(chunk))
        metadata_section_size += len(chunk)
        metadata_section_chunks_alp.append(chunk)

    for audio in audios:
        if audio.metadata_pages is None:
            continue

        chunk = UsmChunk(
            chunk_type=ChunkType.AUDIO,
            payload_type=PayloadType.METADATA,
            payload=audio.metadata_pages,
            padding=metadata_pad,
            channel_number=audio.channel_number,
            encoding=encoding,
        )
        audio.header_page.update("metadata_size", ElementType.I32, len(chunk))
        metadata_section_size += len(chunk)
        metadata_section_chunks_aud.append(chunk)

    metadata_end_payload = bytes("#METADATA END   ===============", "UTF-8") + bytes(1)
    for video in videos:
        chunk = UsmChunk(
            chunk_type=ChunkType.VIDEO,
            payload_type=PayloadType.SECTION_END,
            payload=metadata_end_payload,
            padding=0,  # Based from real USMs
            channel_number=video.channel_number,
            encoding=encoding,
        )
        metadata_section_size += len(chunk)
        metadata_section_chunks_sec_end.append(chunk)

    for alpha in alphas:
        chunk = UsmChunk(
            chunk_type=ChunkType.ALPHA,
            payload_type=PayloadType.SECTION_END,
            payload=metadata_end_payload,
            padding=0,
            channel_number=alpha.channel_number,
            encoding=encoding,
        )
        metadata_section_size += len(chunk)
        metadata_section_chunks_sec_end.append(chunk)

    for audio in audios:
        if audio.metadata_pages is None:
            continue

        chunk = UsmChunk(
            chunk_type=ChunkType.AUDIO,
            payload_type=PayloadType.SECTION_END,
            payload=metadata_end_payload,
            padding=0,  # Based from real USMs
            channel_number=audio.channel_number,
            encoding=encoding,
        )
        metadata_section_size += len(chunk)
        metadata_section_chunks_sec_end.append(chunk)

    # ========= YIELD HEADER PAGE CHUNKS ==========

    for video in videos:
        chunk = UsmChunk(
            chunk_type=ChunkType.VIDEO,
            payload_type=PayloadType.HEADER,
            payload=[video.header_page],
            padding=pad_to_0x40,
            channel_number=video.channel_number,
            encoding=encoding,
        )
        current_position += len(chunk)
        yield chunk, current_position

    for alpha in alphas:
        chunk = UsmChunk(
            chunk_type=ChunkType.ALPHA,
            payload_type=PayloadType.HEADER,
            payload=[alpha.header_page],
            padding=pad_to_0x40,
            channel_number=alpha.channel_number,
            encoding=encoding,
        )
        current_position += len(chunk)
        yield chunk, current_position

    for audio in audios:
        chunk = UsmChunk(
            chunk_type=ChunkType.AUDIO,
            payload_type=PayloadType.HEADER,
            payload=[audio.header_page],
            padding=pad_to_0x40,
            channel_number=audio.channel_number,
            encoding=encoding,
        )
        current_position += len(chunk)
        yield chunk, current_position

    # ========== YIELD HEADER END CHUNKS ==========

    header_end_payload = "#HEADER END     ===============".encode("UTF-8") + bytes(1)
    for video in videos:
        chunk = UsmChunk(
            chunk_type=ChunkType.VIDEO,
            payload_type=PayloadType.SECTION_END,
            payload=header_end_payload,
            padding=0,  # Based from real USMs
            channel_number=video.channel_number,
            encoding=encoding,
        )
        current_position += len(chunk)
        yield chunk, current_position

    for alpha in alphas:
        chunk = UsmChunk(
            chunk_type=ChunkType.ALPHA,
            payload_type=PayloadType.SECTION_END,
            payload=header_end_payload,
            padding=0,
            channel_number=alpha.channel_number,
            encoding=encoding,
        )
        current_position += len(chunk)
        yield chunk, current_position

    for audio in audios:
        chunk = UsmChunk(
            chunk_type=ChunkType.AUDIO,
            payload_type=PayloadType.SECTION_END,
            payload=header_end_payload,
            padding=0,  # Based from real USMs
            channel_number=audio.channel_number,
            encoding=encoding,
        )
        current_position += len(chunk)
        yield chunk, current_position

    # ========= YIELD METADATA CHUNKS ==========

    for chunk in metadata_section_chunks_vid:
        payload = chunk.payload
        if isinstance(payload, bytes):
            raise ValueError("Video metadata is not list of pages.")
        elif id(chunk) in generated_seek_chunks:
            # Add 0x800(crid chunks and _padding) and the size of the entire
            # metadata section to offsets of stream file
            for metadata in payload:
                offset = metadata["ofs_byte"].val
                offset += 0x800 + current_position + metadata_section_size
                metadata.update("ofs_byte", ElementType.I64, offset)

        yield chunk, current_position + metadata_section_size

    for chunk in metadata_section_chunks_alp:
        payload = chunk.payload
        if isinstance(payload, bytes):
            raise ValueError("Alpha metadata is not list of pages.")
        elif id(chunk) in generated_seek_chunks:
            for metadata in payload:
                offset = metadata["ofs_byte"].val
                offset += 0x800 + current_position + metadata_section_size
                metadata.update("ofs_byte", ElementType.I64, offset)

        yield chunk, current_position + metadata_section_size

    for chunk in metadata_section_chunks_aud:
        yield chunk, current_position + metadata_section_size

    for chunk in metadata_section_chunks_sec_end:
        yield chunk, current_position + metadata_section_size


@dataclass
class MuxStats:
    """Statistics collected from a first pass over the muxed stream."""
    total_size: int
    max_chunk: int
    keyframes: Dict[int, List[Tuple[int, int]]]
    minbuf: int = 0


def collect_mux_stats(
    max_frames: int,
    videos: List[UsmVideo],
    audios: List[UsmAudio],
    mode: OpMode = OpMode.NONE,
    video_key: Optional[bytes] = None,
    audio_key: Optional[bytes] = None,
    alphas: Optional[List[UsmVideo]] = None,
    sbt_chunks: Optional[List[UsmChunk]] = None,
) -> MuxStats:
    """Collect statistics from the muxed stream without writing to disk.

    This function performs a first pass over all video and audio chunks to
    compute total size, maximum chunk size, and keyframe offsets. It mirrors
    the interleaving logic of iter_mux_stream but never writes packets to disk.

    Returns:
        MuxStats containing total_size, max_chunk, and keyframes dictionary.
    """
    alphas = alphas or []
    sbt_queue: List[UsmChunk] = [
        c for c in (sbt_chunks or []) if c.payload_type == PayloadType.STREAM
    ]
    sbt_end: List[UsmChunk] = [
        c for c in (sbt_chunks or []) if c.payload_type == PayloadType.SECTION_END
    ]
    sbt_idx = 0

    vid_fps = 30.0
    if videos:
        fn = videos[0].header_page.get("framerate_n")
        fd = videos[0].header_page.get("framerate_d")
        if fn is not None and fd is not None and fd.val:
            vid_fps = fn.val / fd.val

    videos_iter: List[Generator[Tuple[List[UsmChunk], bool], None, None]] = [
        vid.chunks(mode=mode, key=video_key) for vid in videos
    ]
    alphas_iter: List[Generator[Tuple[List[UsmChunk], bool], None, None]] = [
        alp.chunks(mode=mode, key=video_key) for alp in alphas
    ]
    audios_iter: List[Tuple[Generator[List[UsmChunk], None, None], bool]] = [
        (aud.chunks(mode=OpMode.NONE, key=None), True)
        if _is_hca_audio(aud)
        else (aud.chunks(mode=mode, key=audio_key), False)
        for aud in audios
    ]
    audio_lookahead: Dict[Any, Optional[List[UsmChunk]]] = {}

    keyframe_index_and_offsets: Dict[Any, List[Tuple[int, int]]] = defaultdict(
        lambda: list()
    )
    max_packet_size = 1
    current_offset = 0
    chunk_sizes_and_types: List[Tuple[int, ChunkType]] = []

    for index in range(max_frames):
        cur_ms = (index / vid_fps) * 1000.0
        while sbt_idx < len(sbt_queue):
            sc = sbt_queue[sbt_idx]
            sc_ms = (sc.frame_time / sc.frame_rate) * 1000.0 if sc.frame_rate else 0.0
            if sc_ms <= cur_ms:
                chunk_size = len(sc)
                max_packet_size = max(chunk_size, max_packet_size)
                current_offset += chunk_size
                chunk_sizes_and_types.append((chunk_size, sc.chunk_type))
                sbt_idx += 1
            else:
                break

        finished_video_iters = []
        finished_alpha_iters = []
        finished_audio_iters = []

        # Process videos generators
        for i, vid_gen in enumerate(videos_iter):
            try:
                chunks, is_keyframe = next(vid_gen)
                if is_keyframe:
                    keyframe_index_and_offsets[chunks[0].channel_number].append(
                        (index, current_offset)
                    )

                for chunk in chunks:
                    chunk_size = len(chunk)
                    max_packet_size = max(chunk_size, max_packet_size)
                    current_offset += chunk_size
                    chunk_sizes_and_types.append((chunk_size, chunk.chunk_type))
            except StopIteration:
                finished_video_iters.append(i)
                continue

        # Process alphas generators
        for i, alp_gen in enumerate(alphas_iter):
            try:
                chunks, is_keyframe = next(alp_gen)
                if is_keyframe:
                    keyframe_index_and_offsets[("alpha", chunks[0].channel_number)].append(
                        (index, current_offset)
                    )

                for chunk in chunks:
                    chunk_size = len(chunk)
                    max_packet_size = max(chunk_size, max_packet_size)
                    current_offset += chunk_size
                    chunk_sizes_and_types.append((chunk_size, chunk.chunk_type))
            except StopIteration:
                finished_alpha_iters.append(i)
                continue

        # Process audios generators up to the next video frame timestamp
        next_vid_ms = ((index + 1) / vid_fps) * 1000.0
        for i, (aud_gen, is_hca) in enumerate(audios_iter):
            if is_hca:
                while True:
                    if aud_gen in audio_lookahead and audio_lookahead[aud_gen] is not None:
                        chunks = audio_lookahead[aud_gen]
                        aud_ms = (chunks[0].frame_time / chunks[0].frame_rate) * 1000.0 if chunks[0].frame_rate else 0.0
                        if aud_ms >= next_vid_ms:
                            break
                        audio_lookahead[aud_gen] = None
                    else:
                        try:
                            chunks = next(aud_gen)
                        except StopIteration:
                            finished_audio_iters.append(i)
                            break
                        aud_ms = (chunks[0].frame_time / chunks[0].frame_rate) * 1000.0 if chunks[0].frame_rate else 0.0
                        if aud_ms >= next_vid_ms:
                            audio_lookahead[aud_gen] = chunks
                            break
                    for chunk in chunks:
                        chunk_size = len(chunk)
                        max_packet_size = max(chunk_size, max_packet_size)
                        current_offset += chunk_size
                        chunk_sizes_and_types.append((chunk_size, chunk.chunk_type))
            else:
                try:
                    chunks = next(aud_gen)
                    for chunk in chunks:
                        chunk_size = len(chunk)
                        max_packet_size = max(chunk_size, max_packet_size)
                        current_offset += chunk_size
                        chunk_sizes_and_types.append((chunk_size, chunk.chunk_type))
                except StopIteration:
                    finished_audio_iters.append(i)
                    continue

        # Remove finished generators
        videos_iter = [
            vid for i, vid in enumerate(videos_iter) if i not in finished_video_iters
        ]
        alphas_iter = [
            alp for i, alp in enumerate(alphas_iter) if i not in finished_alpha_iters
        ]
        audios_iter = [
            aud for i, aud in enumerate(audios_iter) if i not in finished_audio_iters
        ]

    # Flush any remaining buffered/trailing audio chunks (e.g. HCA tail + SECTION_END)
    for aud_gen, _ in audios_iter:
        pending = audio_lookahead.get(aud_gen)
        if pending is not None:
            for chunk in pending:
                chunk_size = len(chunk)
                max_packet_size = max(chunk_size, max_packet_size)
                current_offset += chunk_size
                chunk_sizes_and_types.append((chunk_size, chunk.chunk_type))
            audio_lookahead[aud_gen] = None
        for chunks in aud_gen:
            for chunk in chunks:
                chunk_size = len(chunk)
                max_packet_size = max(chunk_size, max_packet_size)
                current_offset += chunk_size
                chunk_sizes_and_types.append((chunk_size, chunk.chunk_type))

    while sbt_idx < len(sbt_queue):
        sc = sbt_queue[sbt_idx]
        chunk_size = len(sc)
        max_packet_size = max(chunk_size, max_packet_size)
        current_offset += chunk_size
        chunk_sizes_and_types.append((chunk_size, sc.chunk_type))
        sbt_idx += 1
    for end_chunk in sbt_end:
        chunk_size = len(end_chunk)
        max_packet_size = max(chunk_size, max_packet_size)
        current_offset += chunk_size
        chunk_sizes_and_types.append((chunk_size, end_chunk.chunk_type))

    # USM-level minbuf is the max total byte span across 3 consecutive @SFV chunks
    # (inclusive of all interleaved chunks in between).
    sfv_indices = [
        i for i, (_, ctype) in enumerate(chunk_sizes_and_types) if ctype == ChunkType.VIDEO
    ]
    if len(sfv_indices) >= 3:
        minbuf = max(
            sum(size for size, _ in chunk_sizes_and_types[sfv_indices[i] : sfv_indices[i + 2] + 1])
            for i in range(len(sfv_indices) - 2)
        )
    else:
        minbuf = sum(size for size, _ in chunk_sizes_and_types)

    return MuxStats(
        total_size=current_offset,
        max_chunk=max_packet_size,
        keyframes=keyframe_index_and_offsets,
        minbuf=minbuf,
    )


def iter_mux_stream(
    max_frames: int,
    videos: List[UsmVideo],
    audios: List[UsmAudio],
    mode: OpMode = OpMode.NONE,
    video_key: Optional[bytes] = None,
    audio_key: Optional[bytes] = None,
    alphas: Optional[List[UsmVideo]] = None,
    sbt_chunks: Optional[List[UsmChunk]] = None,
) -> Generator[UsmChunk, None, None]:
    """Stream chunks directly without buffering to disk.

    This function replays the same scheduling logic as collect_mux_stats
    but yields each UsmChunk as soon as it is produced. Because media streams
    are now replayable via stream factories, this second pass can regenerate
    payloads without buffering.

    Yields:
        UsmChunk objects in the order they should appear in the muxed stream.
    """
    alphas = alphas or []
    sbt_queue: List[UsmChunk] = [
        c for c in (sbt_chunks or []) if c.payload_type == PayloadType.STREAM
    ]
    sbt_end: List[UsmChunk] = [
        c for c in (sbt_chunks or []) if c.payload_type == PayloadType.SECTION_END
    ]
    sbt_idx = 0

    vid_fps = 30.0
    if videos:
        fn = videos[0].header_page.get("framerate_n")
        fd = videos[0].header_page.get("framerate_d")
        if fn is not None and fd is not None and fd.val:
            vid_fps = fn.val / fd.val

    videos_iter: List[Generator[Tuple[List[UsmChunk], bool], None, None]] = [
        vid.chunks(mode=mode, key=video_key) for vid in videos
    ]
    alphas_iter: List[Generator[Tuple[List[UsmChunk], bool], None, None]] = [
        alp.chunks(mode=mode, key=video_key) for alp in alphas
    ]
    audios_iter: List[Tuple[Generator[List[UsmChunk], None, None], bool]] = [
        (aud.chunks(mode=OpMode.NONE, key=None), True)
        if _is_hca_audio(aud)
        else (aud.chunks(mode=mode, key=audio_key), False)
        for aud in audios
    ]
    audio_lookahead: Dict[Any, Optional[List[UsmChunk]]] = {}

    for index in range(max_frames):
        # Emit any @SBT subtitle chunks whose start_time has arrived
        cur_ms = (index / vid_fps) * 1000.0
        while sbt_idx < len(sbt_queue):
            sc = sbt_queue[sbt_idx]
            sc_ms = (sc.frame_time / sc.frame_rate) * 1000.0 if sc.frame_rate else 0.0
            if sc_ms <= cur_ms:
                yield sc
                sbt_idx += 1
            else:
                break

        finished_video_iters = []
        finished_alpha_iters = []
        finished_audio_iters = []

        # Process videos generators
        for i, vid_gen in enumerate(videos_iter):
            try:
                chunks, is_keyframe = next(vid_gen)
                # Yield all chunks for this video frame
                for chunk in chunks:
                    yield chunk
            except StopIteration:
                finished_video_iters.append(i)
                continue

        # Process alphas generators
        for i, alp_gen in enumerate(alphas_iter):
            try:
                chunks, is_keyframe = next(alp_gen)
                for chunk in chunks:
                    yield chunk
            except StopIteration:
                finished_alpha_iters.append(i)
                continue

        # Process audios generators (mirror timestamp-based HCA interleaving)
        next_vid_ms = ((index + 1) / vid_fps) * 1000.0
        for i, (aud_gen, is_hca) in enumerate(audios_iter):
            if is_hca:
                while True:
                    if aud_gen in audio_lookahead and audio_lookahead[aud_gen] is not None:
                        chunks = audio_lookahead[aud_gen]
                        aud_ms = (chunks[0].frame_time / chunks[0].frame_rate) * 1000.0 if chunks[0].frame_rate else 0.0
                        if aud_ms >= next_vid_ms:
                            break
                        audio_lookahead[aud_gen] = None
                    else:
                        try:
                            chunks = next(aud_gen)
                        except StopIteration:
                            finished_audio_iters.append(i)
                            break
                        aud_ms = (chunks[0].frame_time / chunks[0].frame_rate) * 1000.0 if chunks[0].frame_rate else 0.0
                        if aud_ms >= next_vid_ms:
                            audio_lookahead[aud_gen] = chunks
                            break
                    for chunk in chunks:
                        yield chunk
            else:
                try:
                    chunks = next(aud_gen)
                    for chunk in chunks:
                        yield chunk
                except StopIteration:
                    finished_audio_iters.append(i)
                    continue

        # Remove finished generators
        videos_iter = [
            vid for i, vid in enumerate(videos_iter) if i not in finished_video_iters
        ]
        alphas_iter = [
            alp for i, alp in enumerate(alphas_iter) if i not in finished_alpha_iters
        ]
        audios_iter = [
            aud for i, aud in enumerate(audios_iter) if i not in finished_audio_iters
        ]

    # Flush any remaining buffered/trailing audio chunks (e.g. HCA tail + SECTION_END)
    for aud_gen, _ in audios_iter:
        pending = audio_lookahead.get(aud_gen)
        if pending is not None:
            for chunk in pending:
                yield chunk
            audio_lookahead[aud_gen] = None
        for chunks in aud_gen:
            for chunk in chunks:
                yield chunk

    # Flush any remaining @SBT chunks and @SBT CONTENTS END
    while sbt_idx < len(sbt_queue):
        yield sbt_queue[sbt_idx]
        sbt_idx += 1
    for end_chunk in sbt_end:
        yield end_chunk
