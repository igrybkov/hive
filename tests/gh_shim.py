"""`gh` for tests that run hive as separate processes: each call loads a
pickled FakeGitHub, answers like `gh api` would, and saves it again.

The file named by HIVE_TEST_GH_STATE holds the state. Only for `gh api`
argv, as FakeGitHub. No network.
"""

from __future__ import annotations

import os
import pickle
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from gh_fake import FakeGitHub  # noqa: E402  (after the path, for the unpickle)


def main() -> int:
    state = Path(os.environ["HIVE_TEST_GH_STATE"])
    fake: FakeGitHub = pickle.loads(state.read_bytes())
    argv = ["gh", *sys.argv[1:]]
    data = sys.stdin.read() if "--input" in argv else None
    result = fake(argv, None, input=data)
    state.write_bytes(pickle.dumps(fake))
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
