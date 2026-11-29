# Pre-registration: bc71 — `--baseline-check` mechanism screen (Haiku 5.5, small)

Written 2026-11-29 before the run. Feature (commits 4705e95, 41a2794): when a pytest run lists failing
ids, KaroX re-runs only those ids on the code as the session found it and appends which failed there too /
passed there / were not found there. No prompt change. $0 evidence: 127/218 pool10-late/pool11 KaroX trials
saw failing pytest ids; 69% of them then ran a stash-and-rerun baseline (36 s per trial). GLM smoke
bc71g (run 46273370657): notes fired in 3/5 trials, 0.5-1 s each, classifications checked by hand correct;
no stash in the trials with notes.

**Tasks.** 20 dev tasks: the second half of the P2 list not run in P2 B1 (`p2_tasks.json[27:47]`):
634 639 641 644 646 649 650 654 656 657 658 659 665 673 674 675 676 681 684 687.

**Arms.** karox6 = dev71 (feature off), karox6b = dev71 + `--baseline-check`. Haiku 5.5, anthropic lane,
1 attempt, parallel 10. Budget ~$0.6, cap $1.

**Primary endpoint (mechanism, less noisy than wall on 20 tasks).** Seconds per trial spent in
stash-style baseline test runs (`git stash|git show HEAD:|git checkout|git worktree` + a test runner), summed
over trials, ratio feature/control. GO to the fresh-pool bar run iff that ratio <= 0.5 AND solves
feature >= control - 1 AND total test-run seconds ratio <= 1.0. Wall and cost reported, not gated (n=20).
