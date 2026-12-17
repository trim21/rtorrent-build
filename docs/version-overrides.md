# Manifest version overrides

Some dependencies are held back in `manifests/*.jsonc` because a newer release
breaks the build. Each override is temporary: it records why the version is
excluded and what upstream fix allows removing it.

## Adding an override

1. Constrain the package's `tag_range` in the affected manifests. The range is
   a PEP 440 specifier, so exclusions use `!=` (for example
   `>=1.88,<2,!=1.93.0`).
2. Add an entry to [Current overrides](#current-overrides) with the affected
   manifests, the reason, upstream references, and the condition for removal.
3. Regenerate the lock files for the affected manifests, for example:

   ```bash
   python build.py lock manifests/qbittorrent-5.3-lt2.jsonc
   ```

   Lock files store a manifest hash, so a manifest edit without re-locking
   fails at load time.

## Removing an override

1. Restore the intended `tag_range` in the manifests.
2. Regenerate the affected lock files and let CI confirm the newer version
   builds.
3. Delete the entry from this document.

## Current overrides

| Package | Manifests | Constraint | Reason | Upstream | Remove when |
| --- | --- | --- | --- | --- | --- |
| boost | `qbittorrent-5.1-lt2`, `qbittorrent-5.2-lt2`, `qbittorrent-5.3-lt1`, `qbittorrent-5.3-lt2` (`qbittorrent-master-lt-mater` inherits `5.2-lt2`) | `>=1.88,<2,!=1.93.0` | Boost 1.93.0 switched Boost.JSON's double serializer from its internal implementation to `boost::charconv::to_chars`, which lives in the compiled `libboost_charconv`. libtorrent consumes Boost.JSON header-only (`BOOST_JSON_HEADER_ONLY` plus `<boost/json/src.hpp>`) and declares only `Boost::headers`, so the final link of `qbittorrent-nox` fails with an undefined `boost::charconv::to_chars` symbol. | [boostorg/json#1233](https://github.com/boostorg/json/issues/1233), [libtorrent#9340](https://github.com/arvidn/libtorrent/issues/9340), [boostorg/json 1.93 changelog](https://github.com/boostorg/json/blob/boost-1.93.0/CHANGELOG.adoc), [same failure in wesnoth](https://github.com/wesnoth/wesnoth/issues/10062) | libtorrent links `Boost::charconv` (or Boost.JSON makes header-only self-contained again), then restore `>=1.88,<2`. |

Only the exact `1.93.0` release is excluded. A future `1.93.x` patch is
allowed and will be picked up by the next lock update; if it still carries the
same Boost.JSON change, widen the exclusion to `!=1.93.*`.
