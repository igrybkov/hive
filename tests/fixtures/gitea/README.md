Hand-built Gitea API responses for `hive work` tests (tests/gitea_fake.py).

No live Gitea 1.27 or Forgejo 17 server was available when these were
written. The shapes follow the swagger at gitea.com (`/swagger.v1.json`,
info.version `29.0.0+dev-444-gb6f232087a`, read 2026-12-14) and the
`/api/v1/version` answer of codeberg.org (Forgejo 17). Re-record them from
live servers when one is at hand.
