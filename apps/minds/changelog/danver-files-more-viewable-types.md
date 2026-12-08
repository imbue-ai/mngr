- The Files behaviors gain a feature per kind of file and name each type Files shows today: plain text beside PDF and Markdown; PNG, JPEG, GIF, WebP, AVIF, BMP, ICO and SVG pictures; MP3, WAV, Ogg, M4A and AAC recordings; MP4, M4V, MOV and WebM videos.

- `test_files_e2e.py` witnesses each in a subtest of its own, from small sample files in `test_only_assets/files_e2e/` at the repository root, where nothing ships: a picture must decode, and a recording or a video must load in the page's player with no media error.
