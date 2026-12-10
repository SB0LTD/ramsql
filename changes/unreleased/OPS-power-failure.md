Storage power failure (release gate): `tools/test_power_failure.py` replays
real power cuts (dm-log-writes) at every flush point and random points of
concurrent commits, checkpoints and online backups on ext4 and xfs, plus
dm-flakey drop/EIO, ENOSPC on WAL appends and checkpoint images, and an
injected fault in every fsync, fdatasync and rename. Fixes it found: a
failed final directory sync of an online backup no longer deletes the files
its published manifest names; and fail-closed WAL recovery (ZPM
durable_log) now opens a database whose last append was cut by the power
loss and reads as zeros to the end of the file (that append was never
synced, so never acknowledged), where it refused with CorruptLogHeader.
Any other WAL damage still refuses to start.
