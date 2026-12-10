Built with Sig 0.6.10 (hosted SDKs, public runtime and the SB0 native compiler
source, e963004), up from 0.6.9. 0.6.10 completes the native aarch64-sb0
backend (vectors, integers to 4096 bits, threads and TLS, 128-bit atomics,
Debug builds) and fixes silent wrong code there, so RamSQL's full server
builds for SB0 with no workarounds.
