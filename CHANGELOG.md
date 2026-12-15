# Changelog

## 1.0.1

- Resolve a paired reader's progress hash through the verified Grimmory book resolver when the Adapter cache has not seen it yet. Confirm the submitted book ID against the resolved hash before writing progress.
- Log the failure category and safe HTTP detail when the background reader upload worker rejects a queued upload.
