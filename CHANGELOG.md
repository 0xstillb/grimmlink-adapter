# Changelog

## 1.0.2

- Verify the primary file ID and type with Grimmory when a database hash mapping lacks a format, including existing cached mappings.
- Support EPUB conversion up to 128 MiB, keep the combined cache at 128 MiB and report conversion failure categories without logging reader positions.

## 1.0.1

- Resolve a paired reader's progress hash through the verified Grimmory book resolver when the Adapter cache has not seen it yet. Confirm the submitted book ID against the resolved hash before writing progress.
- Log the failure category and safe HTTP detail when the background reader upload worker rejects a queued upload.
