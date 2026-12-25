# Archive files written by the reference implementation

Copied from [bluesky-social/jetstream](https://github.com/bluesky-social/jetstream) at commit `f0a197749eb6`,
directory `segment/testdata`, under the MIT licence in this directory. The events in them are synthetic.

| File | Content |
|---|---|
| `golden_block.bin` | One compressed block with three events |
| `golden_seal.bin` | A sealed segment with one block of two events |

They are a check on the reader that does not depend on this repository's own idea of the format.
