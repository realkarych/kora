# Personal maintenance graphs

These graphs can spend model quota and publish live GitHub changes. Use a trusted Personal installation. Review the static settings in each graph before deploying. Compilation, offline preflight and deployment create no schedules.

## Configure the service

- For [dead code](dead_code/graph.py) and [component hardening](component_hardening/graph.py), register the repository as `project`. Allow the live ref `master` and a trusted `suite` profile with a 300 second timeout. For example, set `KORA_REPOSITORIES` to `{"project":{"path":"/absolute/path/to/repo","refs":["master"],"commands":{"suite":{"argv":["uv","run","--offline","--locked","pytest"],"max_timeout_seconds":300}}}}`. Keep local master current or configure the registered upstream. Edit the component IDs and paths to match your project.
- Configure [Personal publisher bindings](../../docs/src/content/docs/extensions.md) in the private file named by `KORA_PERSONAL_PUBLISHERS`. Use `github:reviews` with the matching base branch for drafts. For [video ideas](video_ideas/graph.py) use `github_issue:tracker` with existing labels `type:enhancement` and `type:design`. Replace `alice` with an allowed login or remove `notify_mentions`. Grant direct publishing only to the service. Keep credentials out of agent inputs and use a dedicated account with no publishing tools in the reader's profile.
- Set `KORA_MEDIA_ROOT` to an absolute directory outside Git. Have a trusted local feed place complete videos in a subdirectory per channel, such as `talks/123.mp4`. Use immutable unique filenames. Kora scans those folders each run. It does not download videos. Put trusted `ffprobe` and `ffmpeg` binaries on the service PATH. The graph uses `MediaMode.FRAMES` with up to four timestamped images and no audio. Check the image hashes in the attempt trace. Keep the reader separate from GitHub publishing credentials.
- Restart the service after changing settings. Run `kora preflight infra/graphs/video_ideas/graph.py --json` and repeat for the graphs you intend to use. Resolve missing capabilities before deploying. Local checks do not verify remote access.

## Deploy and schedule

The following commands are examples for an operator. The last command registers an active schedule. Substitute the graph version returned by deployment and your channel names.

```sh
kora deploy infra/graphs/video_ideas/graph.py --json
kora schedule set video_ideas --graph-version "$version" \
  --cron '0 9 * * MON,THU' --timezone Europe/Moscow \
  --param 'channels=["talks","demos"]' --json
```

For the coding graphs use the corresponding file, graph name and version and omit the channels parameter. Change the cron and timezone as needed. Inspect progress with `kora rotation show component_hardening --json` and `kora state show video_ideas --json`. A one-off `kora trigger component_hardening --rotation-target cli` preserves the next automatic target.

The coding graphs require independent confirmation, a real patch, passing tests and changed-tree review. The reviewer and the publication condition use only the suite’s `passed` flag. The publisher checks the full report against the proposed change. A clean audit produces no draft, and an unapproved edit skips `verify`, `review`, and publication to finish cleanly with a `no_change` note.

Both coding graphs set `dedup_key="inputs.change.patch_sha256"`. Within the same namespace, graph and destination, Kora reuses a confirmed open draft for a byte-identical verified patch even if the finding or evidence changes. Any difference in the Git diff bytes produces a distinct key. A new base commit changes the key only if it changes the diff. Earlier drafts with different, manually chosen keys stay separate, so the first run after upgrading can open another draft for the same fix.

The video graph takes the first ten unseen paths in sorted order. Successful reads, including those yielding no ideas, commit their IDs before publication. Failed reads remain eligible. The highest-scoring proposal per key competes for three issue slots. Adjust both the selection limit and the corresponding fan-out limit together. Confirmed deliveries appear in the Personal Inbox. Mention retries reuse the issue.
