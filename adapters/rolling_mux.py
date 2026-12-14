"""Linux-only deterministic MP4 segment selector. No network, shell or shared scratch names."""
import os
import sys
from pathlib import Path

def main():
    # Dedicated single-threaded process: never use preexec_fn in the worker.
    import resource
    import signal
    import ctypes
    parent = int(sys.argv[8])
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or parent != os.getppid():
        raise RuntimeError('PARENT_LOST')
    video, audio, output, ordinal, count, duration, cap = sys.argv[1:8]
    ordinal, count, cap = int(ordinal), int(count), int(cap)
    if not (0 <= ordinal < count <= 32 and 0 < float(duration) <= 32*36000 and
            0 < cap <= 14_000_000_000 and all(Path(s).is_absolute() for s in (video,audio,output))):
        raise ValueError('BAD_SEGMENT_SCOPE')
    # The muxer sees seekable files. Only one descriptor is backed by disk.
    # No user-controlled destination template or symlinks in the working area.
    fd = os.open(output, os.O_RDWR | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    null = os.open(os.devnull, os.O_RDWR)
    for i in range(count):
        os.dup2(fd if i == ordinal else null, 100+i, inheritable=True)
    os.close(fd)
    os.close(null)
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap,cap))
    cuts = ','.join(f'{float(duration)*i/count:.6f}' for i in range(1,count))
    argv = ['ffmpeg','-v','error','-nostdin','-y','-protocol_whitelist','file','-i',video,
            '-protocol_whitelist','file','-i',audio,'-map','0:v:0','-map','1:a:0',
            '-map_metadata','-1','-map_chapters','-1','-threads','1','-c','copy',
            '-f','segment','-segment_format','mp4','-segment_times',cuts,'-segment_start_number','100',
            '-reset_timestamps','1','-segment_list','pipe:1','-segment_list_type','csv','/proc/self/fd/%d']
    os.execvp(argv[0],argv)

if __name__=='__main__':
    main()
