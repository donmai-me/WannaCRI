import logging
import os
import argparse
import pathlib
import platform
import string
import tempfile
import random
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import ffmpeg
from pythonjsonlogger import jsonlogger
from tqdm import tqdm

import wannacri
from .codec import Sofdec2Codec
from .usm import is_usm, Usm, Vp9, H264, Prime, ADX, HCA, OpMode, generate_keys


def create_usm():
    parser = argparse.ArgumentParser("WannaCRI Create USM", allow_abbrev=False)
    parser.add_argument(
        "operation",
        metavar="operation",
        type=str,
        choices=OP_LIST,
        help="Specify operation.",
    )
    parser.add_argument(
        "input",
        metavar="input file path",
        type=existing_file,
        help="Path to video file.",
    )
    parser.add_argument(
        "-a",
        "--input_audio",
        metavar="input audio file path",
        type=existing_file,
        default=None,
        help="Path to audio file.",
    )
    parser.add_argument(
        "-e",
        "--encoding",
        type=str,
        default="shift-jis",
        help="Character encoding used in creating USM. Defaults to shift-jis.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=dir_path,
        default=None,
        help="Output path. Defaults to the same place as input.",
    )
    parser.add_argument(
        "--ffprobe",
        type=str,
        default=".",
        help="Path to ffprobe executable or directory. Defaults to CWD.",
    )
    parser.add_argument(
        "-k", "--key", type=key, default=None, help="Encryption key for encrypted USMs."
    )
    args = parser.parse_args()

    ffprobe_path = find_ffprobe(args.ffprobe)

    codec = Sofdec2Codec.from_file(args.input)
    if codec is Sofdec2Codec.VP9:
        video = Vp9(args.input, ffprobe_path=ffprobe_path)
    elif codec is Sofdec2Codec.H264:
        video = H264(args.input, ffprobe_path=ffprobe_path)
    elif codec is Sofdec2Codec.PRIME:
        video = Prime(args.input, ffprobe_path=ffprobe_path)
    else:
        raise NotImplementedError("Unsupported video codec.")

    audios = None
    if args.input_audio:
        if pathlib.Path(args.input_audio).suffix.lower() == ".adx":
            audios = [ADX(args.input_audio)]
        else:
            audios = [HCA(args.input_audio)]

    # Resolve output directory
    if args.output is None:
        output_dir = pathlib.Path(args.input).parent.resolve()
    else:
        output_dir = pathlib.Path(args.output).resolve()

    # Ensure output directory exists
    os.makedirs(output_dir, exist_ok=True)

    # Construct output filename
    input_filename = pathlib.Path(args.input).stem
    output_path = output_dir / f"{input_filename}.usm"

    video_fmtver = video.crid_page.get("fmtver")
    if video_fmtver is None or not isinstance(video_fmtver.val, int):
        raise ValueError("Video format version not found.")

    usm = Usm(
        videos=[video],
        audios=audios,
        key=args.key,
        version=video_fmtver.val,
    )
    with open(output_path, "wb") as f:
        mode = OpMode.NONE if args.key is None else OpMode.ENCRYPT

        for packet in usm.stream(mode, encoding=args.encoding):
            f.write(packet)

    print("Done creating USM file.")


def extract_usm():
    """One of the main functions in the command-line program. Extracts a USM or extracts
    multiple USMs given a path as input."""
    parser = argparse.ArgumentParser("WannaCRI Extract USM", allow_abbrev=False)
    parser.add_argument(
        "operation",
        metavar="operation",
        type=str,
        choices=OP_LIST,
        help="Specify operation.",
    )
    parser.add_argument(
        "input",
        metavar="input file/folder",
        type=existing_path,
        help="Path to USM file or path.",
    )
    parser.add_argument(
        "-k", "--key", type=key, default=None, help="Decryption key for encrypted USMs."
    )
    parser.add_argument(
        "-e",
        "--encoding",
        type=str,
        default="shift-jis",
        help="Character encoding used in USM. Defaults to shift-jis.",
    )
    parser.add_argument(
        "-p",
        "--pages",
        action="store_const",
        default=False,
        const=True,
        help="Toggle to save USM pages when extracting.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=dir_path,
        default="./output",
        help="Output path. Defaults to a folder named output in CWD.",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=os.cpu_count(),
        help="Number of worker threads. Defaults to CPU count.",
    )
    args = parser.parse_args()

    usmfiles = find_usm(args.input)

    if len(usmfiles) == 0:
        return

    with ThreadPoolExecutor(max_workers=args.workers) as executor, tqdm(
        total=len(usmfiles), desc="Extracting", unit="file", dynamic_ncols=True
    ) as pbar:
        futures = {
            executor.submit(extract_one, usmfile, args): usmfile
            for usmfile in usmfiles
        }
        for future in as_completed(futures):
            try:
                future.result()
            except ValueError:
                tqdm.write(f"ERROR: Please run probe on {futures[future]}")
            finally:
                pbar.update(1)


def probe_usm():
    """One of the main functions in the command-line program. Probes a USM or finds
    multiple USMs and probes them when given a path as input."""
    parser = argparse.ArgumentParser("WannaCRI Probe USM", allow_abbrev=False)
    parser.add_argument(
        "operation",
        metavar="operation",
        type=str,
        choices=OP_LIST,
        help="Specify operation.",
    )
    parser.add_argument(
        "input",
        metavar="input file/folder",
        type=existing_path,
        help="Path to USM file or path.",
    )
    parser.add_argument(
        "-e",
        "--encoding",
        type=str,
        default="shift-jis",
        help="Character encoding used in USM. Defaults to shift-jis.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=dir_path,
        default="./usmlogs",
        help="Output path. Defaults to a folder named usmlogs in CWD.",
    )
    parser.add_argument(
        "--ffprobe",
        type=str,
        default=".",
        help="Path to ffprobe executable or directory. Defaults to CWD.",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=os.cpu_count(),
        help="Number of worker threads. Defaults to CPU count.",
    )
    args = parser.parse_args()

    usmfiles = find_usm(args.input)

    if len(usmfiles) == 0:
        return

    os.makedirs(args.output, exist_ok=True)
    ffprobe_path = find_ffprobe(args.ffprobe)

    with ThreadPoolExecutor(max_workers=args.workers) as executor, tqdm(
        total=len(usmfiles), desc="Probing", unit="file", dynamic_ncols=True
    ) as pbar:
        futures = {
            executor.submit(
                probe_one,
                usmfile,
                args.encoding,
                args.output,
                args.input,
                ffprobe_path,
            ): usmfile
            for usmfile in usmfiles
        }
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                tqdm.write(f"ERROR processing {futures[future]}: {e}")
            finally:
                pbar.update(1)

    print(f'Probe complete. All logs are stored in "{args.output}" folder')


def encrypt_usm():
    parser = argparse.ArgumentParser("WannaCRI Encrypt USM/s", allow_abbrev=False)
    parser.add_argument(
        "operation",
        metavar="operation",
        type=str,
        choices=OP_LIST,
        help="Specify operation.",
    )
    parser.add_argument(
        "input",
        metavar="input file path",
        type=existing_path,
        help="Path to usm file or directory of usm files.",
    )
    parser.add_argument(
        "key", type=key, help="Encryption key."
    )
    parser.add_argument(
        "-e",
        "--encoding",
        type=str,
        default="shift-jis",
        help="Character encoding used in creating USM. Defaults to shift-jis.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=dir_path,
        default=None,
        help="Output path. Defaults to the same place as input.",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=os.cpu_count(),
        help="Number of worker threads. Defaults to CPU count.",
    )
    args = parser.parse_args()

    # Normalize output directory
    if args.output is None:
        outdir = dir_or_parent_dir(args.input)
    else:
        outdir = pathlib.Path(args.output).resolve()

    # Ensure output directory exists
    outdir.mkdir(parents=True, exist_ok=True)

    usmfiles = find_usm(args.input)

    if len(usmfiles) == 0:
        return

    with ThreadPoolExecutor(max_workers=args.workers) as executor, tqdm(
        total=len(usmfiles), desc="Encrypting", unit="file", dynamic_ncols=True
    ) as pbar:
        futures = {
            executor.submit(encrypt_one, filepath, outdir, args.key, args.encoding): filepath
            for filepath in usmfiles
        }
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                tqdm.write(f"ERROR processing {futures[future]}: {e}")
            finally:
                pbar.update(1)


def extract_one(usmfile: str, args) -> None:
    filename = os.path.basename(usmfile)
    usm = Usm.open(usmfile, encoding=args.encoding, key=args.key)
    usm.demux(
        path=args.output,
        save_video=True,
        save_audio=True,
        save_pages=args.pages,
        folder_name=filename,
    )


def probe_one(
    usmfile: str,
    encoding: str,
    out_dir: str,
    input_path: str,
    ffprobe_path: Optional[str],
) -> None:
    filename = os.path.basename(usmfile)
    random_str = "".join(random.choices(string.ascii_letters + string.digits, k=3))
    logname = os.path.join(out_dir, f"{filename}_{random_str}.log")

    # Create per-file logger to avoid handler conflicts
    logger = logging.Logger(f"probe_{filename}_{random_str}")
    logger.setLevel(logging.DEBUG)

    keys = [
        "levelname",
        "asctime",
        "module",
        "funcName",
        "lineno",
        "message",
    ]
    format_str = " ".join(["%({0:s})s".format(key) for key in keys])
    file_handler = logging.FileHandler(logname, "w", encoding="UTF-8")
    file_handler.setFormatter(jsonlogger.JsonFormatter(format_str))
    logger.addHandler(file_handler)

    with tempfile.TemporaryDirectory() as temp_dir:
        logger.info(
            "Info",
            extra={
                "path": usmfile.replace(input_path, ""),
                "version": wannacri.__version__,
                "os": f"{platform.system()} {platform.release()}",
                "is_local_ffprobe": ffprobe_path is not None,
            },
        )

        try:
            usm = Usm.open(usmfile, encoding=encoding)
        except ValueError:
            logger.exception("Error occurred in parsing usm file")
            return

        logger.info("Extracting files")
        try:
            videos, audios = usm.demux(
                path=temp_dir, save_video=True, save_audio=True, save_pages=False
            )
        except ValueError:
            logger.exception("Error occurred in demuxing usm file")
            return

        logger.info("Probing videos")
        try:
            for video in videos:
                info = ffmpeg.probe(
                    video,
                    show_entries="packet=dts,pts_time,pos,flags",
                    cmd="ffprobe" if ffprobe_path is None else ffprobe_path,
                )
                logger.info(
                    "Video info",
                    extra={
                        "path": video,
                        "format": info.get("format"),
                        "streams": info.get("streams"),
                        "packets": info.get("packets"),
                    },
                )
        except (ValueError, RuntimeError):
            logger.exception("Program error occurred in ffmpeg probe in videos")
            return
        except ffmpeg.Error as e:
            logger.exception(
                "FFmpeg error occurred in ffmpeg probe in videos.",
                extra={"stderr": e.stderr},
            )
            return

        logger.info("Probing audios")
        try:
            for audio in audios:
                info = ffmpeg.probe(
                    audio,
                    show_entries="packet=dts,pts_time,pos,flags",
                    cmd="ffprobe" if ffprobe_path is None else ffprobe_path,
                )
                logger.info(
                    "Audio info",
                    extra={
                        "path": audio,
                        "format": info.get("format"),
                        "streams": info.get("streams"),
                        "packets": info.get("packets"),
                    },
                )
        except (ValueError, RuntimeError):
            logger.exception("Program error occurred in ffmpeg probe in audios")
            return
        except ffmpeg.Error as e:
            logger.exception(
                "FFmpeg error occurred in ffmpeg probe in audios.",
                extra={"stderr": e.stderr},
            )
            return

        logger.info("Done probing usm file")


def encrypt_one(
    filepath: str, outdir: pathlib.Path, enc_key: int, encoding: str
) -> None:
    filename = pathlib.PurePath(filepath).name
    usm = Usm.open(filepath, encoding=encoding)
    usm.video_key, usm.audio_key = generate_keys(enc_key)
    # Ensure output directory exists before writing
    outdir.mkdir(parents=True, exist_ok=True)
    dest_path = outdir.joinpath(filename)
    # Write to a temporary file first so encrypting in-place never truncates the source
    fd, tmp_name = tempfile.mkstemp(dir=outdir, prefix=".wannacri_enc_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            for packet in usm.stream(OpMode.ENCRYPT, encoding=encoding):
                out.write(packet)
        usm.close()
        os.replace(tmp_name, dest_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise
    finally:
        usm.close()


OP_DICT = {"extractusm": extract_usm, "createusm": create_usm, "probeusm": probe_usm, "encryptusm": encrypt_usm}
OP_LIST = list(OP_DICT.keys())


def main():
    parser = argparse.ArgumentParser("WannaCRI command line", allow_abbrev=False)
    parser.add_argument(
        "operation",
        metavar="operation",
        type=str,
        choices=OP_LIST,
        help="Specify operation",
    )
    args, _ = parser.parse_known_args()
    print(f"WannaCRI {wannacri.__version__}")

    OP_DICT[args.operation]()


def find_usm(directory: str) -> List[str]:
    """Walks a path to find USMs."""
    if os.path.isfile(directory):
        with open(directory, "rb") as test:
            if not is_usm(test.read(4)):
                raise ValueError("Not a usm file.")

        return [directory]

    print("Finding USM files... ", end="", flush=True)
    usmfiles = []
    for path, _, files in os.walk(directory):
        for f in files:
            filepath = os.path.join(path, f)
            with open(filepath, "rb") as test:
                if is_usm(test.read(4)):
                    usmfiles.append(filepath)

    print(f"Found {len(usmfiles)}")
    return usmfiles


def find_ffprobe(path: str) -> Optional[str]:
    """Find ffprobe.exe in given path."""
    if os.name != "nt":
        # Assume that ffmpeg is installed in Unix systems
        return

    if os.path.isfile(path):
        return path
    if os.path.isdir(path):
        cwdfiles = os.listdir(path)
        for cwdfile in cwdfiles:
            filename = os.path.basename(cwdfile)
            if filename == "ffprobe.exe":
                return os.path.abspath(os.path.join(path, "ffprobe.exe"))


def key(key_str) -> int:
    try:
        return int(key_str, 0)
    except ValueError:
        # Try again but this time we prepend a 0x and parse it as a hex
        key_str = "0x" + key_str

    return int(key_str, 16)


def existing_path(path) -> str:
    if os.path.isfile(path):
        return path
    if os.path.isdir(path):
        return path.rstrip("/\\")

    raise FileNotFoundError(path)


def existing_file(path) -> str:
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    if os.path.isdir(path):
        raise IsADirectoryError(path)

    return path


def dir_path(path) -> str:
    if os.path.isfile(path):
        raise FileExistsError(path)

    return path.rstrip("/\\")

def dir_or_parent_dir(path) -> pathlib.Path:
    path = pathlib.Path(path)
    if path.is_dir():
        return path.resolve()

    return path.parent.resolve()
