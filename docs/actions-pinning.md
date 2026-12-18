# GitHub Actions pins

LAG-1345 hardens the release, auto-fix and CI workflows against mutable external action references. The default branch matched the reviewed revision `408a97ae00398be97b46778b6d0124e674f3f606`. Each tag was resolved to a commit in its publisher's repository. The major versions are unchanged.

| Workflow | Publisher/action | Tag | Commit | References |
| --- | --- | --- | --- | ---: |
| release | [actions/checkout](https://github.com/actions/checkout) | v4 | `11d5960a326750d5838078e36cf38b85af677262` | 1 |
| release | [actions/setup-python](https://github.com/actions/setup-python) | v7 | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` | 1 |
| release | [softprops/action-gh-release](https://github.com/softprops/action-gh-release) | v3 | `76df9a0d4636bcedaa4271df5a97749b18adabf5` | 1 |
| auto-fix | [actions/checkout](https://github.com/actions/checkout) | v4 | `11d5960a326750d5838078e36cf38b85af677262` | 1 |
| auto-fix | [actions/setup-python](https://github.com/actions/setup-python) | v7 | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` | 1 |
| auto-fix | [peter-evans/create-pull-request](https://github.com/peter-evans/create-pull-request) | v8 | `197560e40247a4a511e4a792e6dbcfbcabd37b03` | 1 |
| CI | [actions/checkout](https://github.com/actions/checkout) | v4 | `11d5960a326750d5838078e36cf38b85af677262` | 6 |
| CI | [actions/setup-python](https://github.com/actions/setup-python) | v7 | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` | 6 |
| CI | [actions/upload-artifact](https://github.com/actions/upload-artifact) | v7 | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` | 1 |
| CI | [actions/github-script](https://github.com/actions/github-script) | v9 | `3a2844b7e9c422d3c10d287c895573f7108da1b3` | 1 |
| | | | **Total** | **20** |

All workflows default to `contents: read`. The draft-release job has `contents: write` for release creation, the auto-fix job has `contents: write` and `pull-requests: write` for opening its PR, and the coverage-comment job has `pull-requests: write` with `contents: read`.

The release `v*` tag filter, auto-fix schedule and manual trigger, CI triggers, and existing weekly GitHub Actions Dependabot entry are preserved. No release or scheduled auto-fix run was triggered for this change.

For future action updates, verify each upstream release commit in its publisher repository and keep the version comment alongside the pin.
