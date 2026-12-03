# Third-Party Notices

QuickQuip source code is licensed under [WTFPL v2](LICENSE). Prebuilt release
artifacts (such as Docker images and Windows packages) bundle third-party
Python dependencies installed from `requirements.txt`. The following copyleft
components are included in binary or package distributions:

## pilk-nogil (0.4.3)

- **License**: GNU General Public License v3.0 (GPL-3.0)
- **Upstream repository**: https://github.com/MelodyYuuka/pilk-nogil
- **PyPI release & source distribution**: https://pypi.org/project/pilk-nogil/0.4.3/
- **Underlying codec**: Based on Skype SILK SDK (BSD-3-Clause) and `silk-v3-decoder`.
- **Usage in QuickQuip**: Invoked inside an isolated subprocess (`quickquip.generation.audio_worker`) to decode raw SILK v3 voice messages into WAV for ASR.

## lunardate

- **License**: GNU General Public License v3.0 or later (GPL-3.0-or-later)
- **Upstream repository**: https://github.com/lidaobing/python-lunardate
- **PyPI release & source distribution**: https://pypi.org/project/lunardate/
- **Usage in QuickQuip**: Pure-Python Chinese lunar calendar date calculation in `quickquip.chat.festival`.

## Bundled Web Admin Fonts (SIL Open Font License 1.1)

Prebuilt Web Admin frontend bundles (`frontend/dist/`) self-host the following
font software packages licensed under the SIL Open Font License, Version 1.1:

- **Google Sans Flex** (`@fontsource-variable/google-sans-flex`)
  - Copyright 2015 Google LLC. All Rights Reserved.
  - Upstream: https://github.com/fontsource/font-files
- **Noto Sans SC** (`@fontsource-variable/noto-sans-sc`)
  - Copyright Google Inc.
  - Upstream: https://github.com/fontsource/font-files

```text
-----------------------------------------------------------
SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007
-----------------------------------------------------------

PREAMBLE
The goals of the Open Font License (OFL) are to stimulate worldwide
development of collaborative font projects, to support the font creation
efforts of academic and linguistic communities, and to provide a free and
open framework in which fonts may be shared and improved in partnership
with others.

The OFL allows the licensed fonts to be used, studied, modified and
redistributed freely as long as they are not sold by themselves. The
fonts, including any derivative works, can be bundled, embedded,
redistributed and/or sold with any software provided that any reserved
names are not used by derivative works. The fonts and derivatives,
however, cannot be released under any other type of license. The
requirement for fonts to remain under this license does not apply
to any document created using the fonts or their derivatives.

DEFINITIONS
"Font Software" refers to the set of files released by the Copyright
Holder(s) under this license and clearly marked as such. This may
include source files, build scripts and documentation.

"Reserved Font Name" refers to any names specified as such after the
copyright statement(s).

"Original Version" refers to the collection of Font Software components as
distributed by the Copyright Holder(s).

"Modified Version" refers to any derivative made by adding to, deleting,
or substituting -- in part or in whole -- any of the components of the
Original Version, by changing formats or by porting the Font Software to a
new environment.

"Author" refers to any designer, engineer, programmer, technical
writer or other person who contributed to the Font Software.

PERMISSION & CONDITIONS
Permission is hereby granted, free of charge, to any person obtaining
a copy of the Font Software, to use, study, copy, merge, embed, modify,
redistribute, and sell modified and unmodified copies of the Font
Software, subject to the following conditions:

1) Neither the Font Software nor any of its individual components,
in Original or Modified Versions, may be sold by itself.

2) Original or Modified Versions of the Font Software may be bundled,
redistributed and/or sold with any software, provided that each copy
contains the above copyright notice and this license. These can be
included either as stand-alone text files, human-readable headers or
in the appropriate machine-readable metadata fields within text or
binary files as long as those fields can be easily viewed by the user.

3) No Modified Version of the Font Software may use the Reserved Font
Name(s) unless explicit written permission is granted by the corresponding
Copyright Holder. This restriction only applies to the primary font name as
presented to the users.

4) The name(s) of the Copyright Holder(s) or the Author(s) of the Font
Software shall not be used to promote, endorse or advertise any
Modified Version, except to acknowledge the contribution(s) of the
Copyright Holder(s) and the Author(s) or with their explicit written
permission.

5) The Font Software, modified or unmodified, in part or in whole,
must be distributed entirely under this license, and must not be
distributed under any other license. The requirement for fonts to
remain under this license does not apply to any document created
using the Font Software.

TERMINATION
This license becomes null and void if any of the above conditions are
not met.

DISCLAIMER
THE FONT SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO ANY WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT
OF COPYRIGHT, PATENT, TRADEMARK, OR OTHER RIGHT. IN NO EVENT SHALL THE
COPYRIGHT HOLDER BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
INCLUDING ANY GENERAL, SPECIAL, INDIRECT, INCIDENTAL, OR CONSEQUENTIAL
DAMAGES, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF THE USE OR INABILITY TO USE THE FONT SOFTWARE OR FROM
OTHER DEALINGS IN THE FONT SOFTWARE.
```
