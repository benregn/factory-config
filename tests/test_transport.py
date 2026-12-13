"""Direct unit tests for the transport boundary — the first time quoting and
the probe classification are testable without the fake-ssh harness.

The quoting tables pin exact output tokens (not a recomputation through
shlex — the literals are the contract): the wire suites assert whole remote
command strings, these pin the quoting primitives the compounds assemble
with. The probe tests pin decision 1/7: transport failure raises
TransientError through the one classification path; every remote exit
status returns as data.
"""

import subprocess
import unittest
from pathlib import Path
from unittest import mock

from factory.control.config import Config
from factory.control.transport import FactoryError, Runner, TransientError


def _runner() -> Runner:
    # db_path is never touched — Runner is the subprocess boundary only.
    return Runner(
        Config(db_path=Path("/nonexistent"), worker="fake-worker", driver_dir="~/d")
    )


class QuotingTableTest(unittest.TestCase):
    def test_remote_path_table(self):
        cases = {
            # tilde forms: a quoted '~/...' would never tilde-expand on the
            # remote shell, so ~/x travels as "$HOME"/x
            "~/factory-work": '"$HOME"/factory-work',
            "~": '"$HOME"',
            "~/": '"$HOME"/',
            "~/x.y": '"$HOME"/x.y',
            # a space anywhere in the remainder quotes the remainder,
            # the "$HOME" token still outside the quotes
            "~/a b": "\"$HOME\"'/a b'",
            "~/it's": "\"$HOME\"'/it'\"'\"'s'",
            # non-tilde paths are plain quoted data
            "/abs/path": "/abs/path",
            "plain": "plain",
        }
        for given, want in cases.items():
            with self.subTest(given=given):
                self.assertEqual(want, Runner.remote_path(given))

    def test_remote_arg_table(self):
        cases = {
            # path-looking tokens become remote paths
            "~/factory-work": '"$HOME"/factory-work',
            "~": '"$HOME"',
            # everything else is plain quoted data — shell metacharacters
            # and spaces wrapped, safe tokens through untouched
            "run-42": "run-42",
            "plain-arg": "plain-arg",
            "--expect-run": "--expect-run",
            "with space": "'with space'",
            "with'quote": "'with'\"'\"'quote'",
            "a;b": "'a;b'",
            "": "''",
        }
        for given, want in cases.items():
            with self.subTest(given=given):
                self.assertEqual(want, Runner.remote_arg(given))


def _cp(rc: int, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["ssh"], returncode=rc, stdout=out, stderr=err
    )


class ProbeClassificationTest(unittest.TestCase):
    """subprocess.run is the stubbed layer; probe() must classify, never
    pass raw exceptions or nonzero remote statuses through."""

    def setUp(self) -> None:
        self.runner = _runner()

    def _probe_rc(self, rc: int) -> subprocess.CompletedProcess[str]:
        with mock.patch("subprocess.run", return_value=_cp(rc)):
            return self.runner.probe("anything")

    def test_remote_exit_statuses_return_as_data(self):
        for rc in (0, 1, 2, 124, 137):
            with self.subTest(rc=rc):
                p = self._probe_rc(rc)
                self.assertEqual(rc, p.returncode)

    def test_ssh_transport_255_raises_transient(self):
        # ssh reserves 255 for its own transport failures: an UNKNOWN
        # outcome, never data.
        with (
            mock.patch("subprocess.run", return_value=_cp(255, err="conn refused")),
            self.assertRaises(TransientError),
        ):
            self.runner.probe("anything")

    def test_subprocess_timeout_raises_transient(self):
        with (
            mock.patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=5),
            ),
            self.assertRaises(TransientError),
        ):
            self.runner.probe("anything")

    def test_oserror_raises_transient(self):
        with (
            mock.patch("subprocess.run", side_effect=OSError("no such binary")),
            self.assertRaises(TransientError),
        ):
            self.runner.probe("anything")

    def test_ssh_shares_the_classification(self):
        # The one classification path: ssh() turns remote nonzero into
        # FactoryError, transport failure into the same TransientError.
        with (
            mock.patch("subprocess.run", return_value=_cp(3, err="verb failed")),
            self.assertRaises(FactoryError),
        ):
            self.runner.ssh("anything")
        with (
            mock.patch("subprocess.run", return_value=_cp(255)),
            self.assertRaises(TransientError),
        ):
            self.runner.ssh("anything")
        with mock.patch("subprocess.run", return_value=_cp(0, out="payload")):
            self.assertEqual("payload", self.runner.ssh("anything"))

    def test_factory_probe_builds_the_tool_wire_shape_with_rc_as_data(self):
        # The probe counterpart of factory(): the remote string is the exact
        # shape tool() assembles (the fake-ssh harness pattern-matches it),
        # and the verb's nonzero exit returns as data instead of raising —
        # turn-stop's confirmed-in-spite-of-rc1 edge depends on both.
        captured = {}

        def fake_run(argv, **kw):
            captured["remote"] = argv[-1]
            return _cp(1, out='{"confirmed":true}')

        with mock.patch("subprocess.run", side_effect=fake_run):
            p = self.runner.factory_probe("~/driver", "turn-stop", "~/x/turns/k")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout, '{"confirmed":true}')
        remote = captured["remote"]
        self.assertIn('cd "$HOME"/driver', remote)
        self.assertIn("exec ", remote)
        self.assertIn("factory turn-stop ", remote)
        self.assertIn('"$HOME"/x/turns/k', remote)
        # And tool() itself still assembles the identical string through the
        # one construction — extraction changed no wire bytes.
        self.assertEqual(
            remote,
            self.runner.tool_remote("~/driver", "factory turn-stop", "~/x/turns/k"),
        )


if __name__ == "__main__":
    unittest.main()
