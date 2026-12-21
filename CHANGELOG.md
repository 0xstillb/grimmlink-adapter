# Changelog

## 1.1.2

- Explain per-book metadata errors and show safe filesystem error codes and practical recovery guidance.
- Distinguish missing covers from paths outside the library and handle common OPF cover and Thai series formats.
- Accept flat series fields in metadata sidecars and handle oversized optional sidecar filenames.
- Compare description whitespace consistently when reviewing metadata sources.

## 1.1.1

- Reorganize Readers and Settings, move account confirmation into the management action, and use the sole linked account automatically for pairing and revocation.
- When only one account is linked, anyone with access to the Adapter UI can pair or revoke readers. Restrict access to a trusted private network.

## 1.1.0

- Redesign the bilingual Dashboard around account-scoped library and reader activity, with three browser-rendered views, reduced motion, local fonts, light and dark themes, per-library schedules and missing-field sync.
- Switch visual modes automatically based on metadata activity, with a manual override and smoother transitions.
- Default new library policies to 15 minutes, stagger automatic scans, defer batches during reader transfers and extend quiet intervals up to an hour. Reuse unchanged file checks for up to 24 hours and batch their history writes.
- Reuse verified identities inside progress and metadata requests. Skip a second book lookup for an active READING position. Keep first-position checks and write confirmation.
- Redact pairing credentials, reader proofs and sensitive request paths in logs. Return a stable internal_error for unexpected failures without copying exception text into responses.
- Add the [joint Adapter and KOReader release checklist](docs/RELEASE_CHECKLIST.md).
- Add paired reader recovery for failed receipts and reviewed progress conflicts. Keep unresolved changes encrypted. Prune completed history in small batches and checkpoint SQLite without waiting for readers.
- Limit metadata work per batch, yield to foreground sync and release idle conversion resources. Preserve queue order across temporary failures and concurrent submissions.
- Preserve annotation colors, notes and edited bookmarks on Grimmory. Use its 10-point rating scale.

## 1.0.2

- Verify the primary file ID and type with Grimmory when a database hash mapping lacks a format, including existing cached mappings.
- Support EPUB conversion up to 128 MiB, keep the combined cache at 128 MiB and report conversion failure categories without logging reader positions.

## 1.0.1

- Resolve a paired reader's progress hash through the verified Grimmory book resolver when the Adapter cache has not seen it yet. Confirm the submitted book ID against the resolved hash before writing progress.
- Log the failure category and safe HTTP detail when the background reader upload worker rejects a queued upload.
