# Third-party notices

This plugin is a Python port of the public query, account, local reading, request-signing and font-decryption logic from [fysh1010/mcp-server-fanqie](https://github.com/fysh1010/mcp-server-fanqie) (MIT License, Copyright (c) 2026 fysh1010):

- `fanqie_client.py`, `fanqie_reading.py`: ported from `server/core.mjs`, `server/app.mjs`, `server/accounts.mjs`, `server/reading*.mjs`, `server/local-index.mjs`.
- `fanqie_sign.py`: ported from `server/sign.mjs`, which ports Argus/Ladon request-signing algorithms from the MIT-licensed [tr4cex/TikTok-Encryption](https://github.com/tr4cex/TikTok-Encryption), specifically `signer/argus.py`, `signer/ladon.py` and `signer/lib/Simon.py`. Copyright (c) 2024 TikTok Encryption Project.
- `fanqie_font.py`: ported from `src/fontDecrypt.ts`, based on research at https://blog.csdn.net/m0_57265868/article/details/137511029.

## Upstream license (fysh1010/mcp-server-fanqie)

MIT License

Copyright (c) 2026 fysh1010

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

## TikTok-Encryption license and disclaimer

MIT License

Copyright (c) 2024 TikTok Encryption Project

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

EDUCATIONAL USE DISCLAIMER:
This software is intended for educational and research purposes only.
Users are responsible for ensuring their use complies with applicable laws
and terms of service. The authors disclaim any responsibility for misuse
of this software.
