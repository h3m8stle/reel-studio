# Rebuild instead of porting the previous harness

The previous repository (`short-video-harness`, about 29,000 lines and 2,050 tests)
built a complete safety and review layer before any pack could make a real video, and
never produced one. `reel` is rebuilt from scratch: its ideas, edge cases and tests are
reused as references, but no code is copied in bulk. Each phase ends on a result that
can be used for real; for v1, a real Short and a real Long from one pack that the owner
would publish. A feature enters a phase only if that phase's result needs it.
