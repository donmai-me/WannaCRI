import os
from typing import Generator, Tuple, Optional, List, Callable

import ffmpeg

from .tools import create_video_crid_page, create_video_header_page
from .protocols import UsmVideo
from ..page import UsmPage


class GenericVideo(UsmVideo):
    """Generic videos container used for storing videos
    channels in Usm files. Use other containers when creating
    USMs from videos files."""

    def __init__(
        self,
        stream_factory: Callable[[], Generator[Tuple[bytes, bool], None, None]],
        crid_page: Optional[UsmPage] = None,
        header_page: Optional[UsmPage] = None,
        length: int = 0,
        channel_number: int = 0,
        metadata_pages: Optional[List[UsmPage]] = None,
        is_alpha: bool = False,
    ):
        self._stream_factory = stream_factory
        self._crid_page = crid_page
        self._header_page = header_page
        self._length = length
        self._channel_number = channel_number
        self._metadata_pages = metadata_pages
        self.is_alpha = is_alpha


class Vp9(UsmVideo):
    def __init__(
        self,
        filepath: str,
        channel_number: int = 0,
        format_version: int = 16777984,
        ffprobe_path: Optional[str] = None,
    ):
        if ffprobe_path is None:
            info = ffmpeg.probe(filepath, show_entries="packet=dts,pts_time,pos,flags")
        else:
            info = ffmpeg.probe(
                filepath,
                cmd=ffprobe_path,
                show_entries="packet=dts,pts_time,pos,flags",
            )

        if len(info.get("streams")) == 0:
            raise ValueError("File has no videos streams.")
        if info.get("format").get("format_name") != "ivf":
            raise ValueError("File is not an ivf.")
        if info.get("streams")[0].get("codec_name") != "vp9":
            raise ValueError("File is not a VP9 videos.")

        filesize = os.path.getsize(filepath)
        filename = os.path.basename(filepath)

        video_stream = info.get("streams")[0]
        framerate = int(video_stream.get("r_frame_rate").split("/")[0]) / int(
            video_stream.get("r_frame_rate").split("/")[1]
        )

        frames = info.get("packets")
        # Store frame indices instead of DTS timestamps for keyframe tracking
        keyframe_indices = [i for i, frame in enumerate(frames) if "K" in frame.get("flags")]
        max_size = 0
        sizes = []
        for i, frame in enumerate(frames):
            frame_offset = int(frame.get("pos"))
            if i == len(frames) - 1:
                frame_size = filesize - frame_offset
            elif i == 0:
                frame_size = int(frames[i + 1].get("pos"))
            else:
                frame_size = int(frames[i + 1].get("pos")) - frame_offset

            max_size = max(max_size, frame_size)
            sizes.append(frame_size)

        max_padding_size = 0x20 - (max_size % 0x20) if max_size % 0x20 != 0 else 0
        max_packed_size = 0x20 + max_size + max_padding_size

        self._crid_page = create_video_crid_page(
            filename=filename,
            filesize=filesize,
            max_size=max_size,
            format_version=format_version,
            channel_number=channel_number,
            bitrate=int(info.get("format").get("bit_rate")),
        )

        self._header_page = create_video_header_page(
            num_frames=len(frames),
            num_keyframes=len(keyframe_indices),
            framerate=framerate,
            max_packed_size=max_packed_size,
            mpeg_codec=9,  # Value for VP9 USMs
            mpeg_dcprec=0,  # Value for VP9 USMs
            ffprobe_video_stream=video_stream,
        )

        # Store filepath and metadata for replayable streams
        self._filepath = filepath
        self._packet_sizes = sizes
        self._keyframe_indices = keyframe_indices

        # Create a factory function that can be called multiple times
        # to generate fresh streams. Factories must be side-effect free
        # and reopen their sources each time.
        def make_stream_factory(
            path: str, packet_sizes: List[int], keyframe_indices: List[int]
        ) -> Callable[[], Generator[Tuple[bytes, bool], None, None]]:
            keyframe_set = set(keyframe_indices)  # Precompute set for O(1) lookup

            def stream_factory() -> Generator[Tuple[bytes, bool], None, None]:
                """Factory that returns a fresh generator each time it's called.
                Opens the file on demand and iterates frames using cached descriptors."""
                video = open(path, "rb")
                try:
                    for index, size in enumerate(packet_sizes):
                        is_keyframe = index in keyframe_set
                        yield video.read(size), is_keyframe
                finally:
                    video.close()

            return stream_factory

        self._stream_factory = make_stream_factory(filepath, sizes, keyframe_indices)
        self._length = len(frames)
        self._channel_number = channel_number
        self._metadata_pages = None

class H264(UsmVideo):
    def __init__(
        self,
        filepath: str,
        channel_number: int = 0,
        format_version: int = 0,
        ffprobe_path: Optional[str] = None,
        framerate: Optional[float] = None,
    ):
        if ffprobe_path is None:
            info = ffmpeg.probe(filepath, show_entries="packet=dts,pts_time,pos,flags")
        else:
            info = ffmpeg.probe(
                filepath,
                cmd=ffprobe_path,
                show_entries="packet=dts,pts_time,pos,flags",
            )

        if len(info.get("streams")) == 0:
            raise ValueError("File has no videos streams.")
        if info.get("format").get("format_name") != "h264" :
            raise ValueError("File is not a raw H.264 video stream.")
        if info.get("streams")[0].get("codec_name") != "h264":
            raise ValueError("File is not a valid H.264 stream.")

        filesize = os.path.getsize(filepath)
        filename = os.path.basename(filepath)

        video_stream = info.get("streams")[0]
        if framerate is None:
            framerate = int(video_stream.get("r_frame_rate").split("/")[0]) / int(
                video_stream.get("r_frame_rate").split("/")[1]
            )

        frames = info.get("packets")
        # Store frame indices instead of DTS timestamps for keyframe tracking
        keyframe_indices = [i for i, frame in enumerate(frames) if "K" in frame.get("flags")]
        max_size = 0
        sizes = []
        for i, frame in enumerate(frames):
            frame_offset = int(frame.get("pos"))
            if i == len(frames) - 1:
                frame_size = filesize - frame_offset
            elif i == 0:
                frame_size = int(frames[i + 1].get("pos"))
            else:
                frame_size = int(frames[i + 1].get("pos")) - frame_offset

            max_size = max(max_size, frame_size)
            sizes.append(frame_size)

        max_padding_size = 0x20 - (max_size % 0x20) if max_size % 0x20 != 0 else 0
        max_packed_size = 0x20 + max_size + max_padding_size

        self._crid_page = create_video_crid_page(
            filename=filename,
            filesize=filesize,
            max_size=max_size,
            format_version=format_version,
            channel_number=channel_number,
            bitrate=0,
        )

        self._header_page = create_video_header_page(
            num_frames=len(frames),
            num_keyframes=len(keyframe_indices),
            framerate=framerate,
            max_packed_size=max_packed_size,
            mpeg_codec=5,  # Value for H.264 USMs
            mpeg_dcprec=11,  # Value for H.264 USMs
            ffprobe_video_stream=video_stream,
        )

        # Store filepath and metadata for replayable streams
        self._filepath = filepath
        self._packet_sizes = sizes
        self._keyframe_indices = keyframe_indices

        # Create a factory function that can be called multiple times
        # to generate fresh streams. Factories must be side-effect free
        # and reopen their sources each time.
        def make_stream_factory(
            path: str, packet_sizes: List[int], keyframe_indices: List[int]
        ) -> Callable[[], Generator[Tuple[bytes, bool], None, None]]:
            keyframe_set = set(keyframe_indices)  # Precompute set for O(1) lookup

            def stream_factory() -> Generator[Tuple[bytes, bool], None, None]:
                """Factory that returns a fresh generator each time it's called.
                Opens the file on demand and iterates frames using cached descriptors."""
                video = open(path, "rb")
                try:
                    for index, size in enumerate(packet_sizes):
                        is_keyframe = index in keyframe_set
                        yield video.read(size), is_keyframe
                finally:
                    video.close()

            return stream_factory

        self._stream_factory = make_stream_factory(filepath, sizes, keyframe_indices)
        self._length = len(frames)
        self._channel_number = channel_number
        self._metadata_pages = None


class Prime(UsmVideo):
    """Sofdec.Prime (MPEG-1) video container for creating USM video tracks."""

    def __init__(
        self,
        filepath: str,
        channel_number: int = 0,
        format_version: int = 0,
        ffprobe_path: Optional[str] = None,
        framerate: Optional[float] = None,
        mpeg_dcprec: int = 11,
    ):
        if ffprobe_path is None:
            info = ffmpeg.probe(filepath, show_entries="packet=dts,pts_time,pos,flags")
        else:
            info = ffmpeg.probe(
                filepath,
                cmd=ffprobe_path,
                show_entries="packet=dts,pts_time,pos,flags",
            )

        if len(info.get("streams")) == 0:
            raise ValueError("File has no video streams.")
        video_stream = info.get("streams")[0]
        if video_stream.get("codec_name") != "mpeg1video":
            raise ValueError("File is not a valid MPEG-1 (Prime) video stream.")

        filesize = os.path.getsize(filepath)
        filename = os.path.basename(filepath)

        if framerate is None:
            num, den = video_stream.get("r_frame_rate").split("/")
            framerate = int(num) / int(den)

        frames = info.get("packets")
        keyframe_indices = [i for i, frame in enumerate(frames) if "K" in frame.get("flags", "")]
        max_size = 0
        sizes = []
        for i, frame in enumerate(frames):
            frame_offset = int(frame.get("pos"))
            if i == len(frames) - 1:
                frame_size = filesize - frame_offset
            elif i == 0:
                frame_size = int(frames[i + 1].get("pos"))
            else:
                frame_size = int(frames[i + 1].get("pos")) - frame_offset

            max_size = max(max_size, frame_size)
            sizes.append(frame_size)

        max_padding_size = 0x20 - (max_size % 0x20) if max_size % 0x20 != 0 else 0
        max_packed_size = 0x20 + max_size + max_padding_size
        duration_seconds = len(frames) / framerate if framerate > 0 else 0
        bitrate = int(filesize * 8 / duration_seconds) if duration_seconds > 0 else 0

        self._crid_page = create_video_crid_page(
            filename=filename,
            filesize=filesize,
            max_size=max_size,
            format_version=format_version,
            channel_number=channel_number,
            bitrate=bitrate,
        )

        self._header_page = create_video_header_page(
            num_frames=len(frames),
            num_keyframes=len(keyframe_indices),
            framerate=framerate,
            max_packed_size=max_packed_size,
            mpeg_codec=1,  # Value for Prime (MPEG-1) USMs
            mpeg_dcprec=mpeg_dcprec,
            ffprobe_video_stream=video_stream,
        )

        self._filepath = filepath
        self._packet_sizes = sizes
        self._keyframe_indices = keyframe_indices

        def make_stream_factory(
            path: str, packet_sizes: List[int], keyframe_indices: List[int]
        ) -> Callable[[], Generator[Tuple[bytes, bool], None, None]]:
            keyframe_set = set(keyframe_indices)

            def stream_factory() -> Generator[Tuple[bytes, bool], None, None]:
                with open(path, "rb") as video:
                    for index, size in enumerate(packet_sizes):
                        yield video.read(size), index in keyframe_set

            return stream_factory

        self._stream_factory = make_stream_factory(filepath, sizes, keyframe_indices)
        self._length = len(frames)
        self._channel_number = channel_number
        self._metadata_pages = None