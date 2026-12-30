# SDK-016D.4E.2A — native extended-history capacity and cost qualification
Use the existing rolling history audit unchanged and the exact existing native
consumer. Build one private 128-span fixture with a decision in span 1 and its
reported outcome in span 128. At 64, 96 and 128, take two full audit timings
and one accepted-prefix live acquisition timing; verify exact source reconstruction,
pending observations, and unchanged native journal bytes. Verify the configured
128-span cap refuses a 129th claim before publication. This measures the
reference implementation, not an optimized algorithm. Full 16 MiB capacity,
native 1024 checkpoint cap, rolling intent/rotation and live model economics
are not established by this test. No runtime code changes.
