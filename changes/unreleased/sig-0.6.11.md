Built with Sig 0.6.11 (e963004 -> 277105d): four silent wrong-code fixes in
the native aarch64-sb0 backend found running RamSQL's full server on Galaxy
(global slice length, struct fields past 16 MiB, arrays of optionals, a
stack spill more than 4 KiB down).
