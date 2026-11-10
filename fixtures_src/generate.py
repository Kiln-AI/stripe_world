r"""How every fixture in `fixtures/` is made. Commit it, because it is the recipe.

A fixture is a binary artifact, and a binary artifact with no source is one
nobody can change. This module is that source: one builder per fixture, each
taking a blank instance and filling it.

Rebuild one fixture by deleting its directory and re-running the recipe:

    rm -rf fixtures/<id> && uv run python fixtures_src/generate.py <id>

With no arguments, every fixture is rebuilt in order: `empty`, `small_co`,
`big_co`, each from its own blank instance. Do not use `seahaven fixture freeze
--run` for the company fixtures: that path opens the instance without the
test-mode startup and without a fixed clock, so it cannot reproduce them.

Every build starts from a blank instance at `NOW` on a `fixed` clock, opened
with that fixture's `STARTUP` options (the companies are test-mode accounts).
`build` carries `NOW`, the startup options and the description for you, which
is what makes it the thing a test calls. Hand it `world=` and the fixture is
frozen into *that* world's fixtures directory, so a test that rebuilds a fixture
to compare it with the committed bytes builds into a temporary directory.

The company builders replay history through the world's own code
(`fixtures_src/replay/`). Nothing here reads the wall clock, and nothing here is
random outside `ctx.ids`.
"""

import copy
import hashlib
import importlib
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

import seahaven

__all__ = [
    "BUILDERS",
    "DESCRIPTIONS",
    "NOW",
    "STARTUP",
    "UNCOMMITTED_STATE",
    "big_co",
    "build",
    "empty",
    "ensure",
    "main",
    "small_co",
]

# The instant every fixture of this world is frozen at: the one `build` passes,
# chosen once and never moved. This same literal is
# `BLANK_NOW` in `tests/conftest.py`, so a blank test instance and the frozen
# fixtures share one instant by construction (`components/fixtures.md`).
NOW = "2026-09-01T14:00:00.000Z"


def empty(inst: seahaven.Instance) -> None:
    """`empty`: the schema and the sandbox account it seeds, stamped live.

    Deliberately does no work. It exists so that the first fixture is made the
    same way every later one is, and so it has a source like the rest.
    """


def _company_builder(package: str) -> Callable[[seahaven.Instance], None]:
    """A company package's `build`, imported only when that fixture is built: the companies
    replay thousands of steps through the world, and `empty` should not pay for importing them."""
    return importlib.import_module(package).build


def small_co(inst: seahaven.Instance) -> None:
    """`small_co`: Wrenfield Labs (components/small_co.md), imported when built."""
    _company_builder("fixtures_src.small_co")(inst)


def big_co(inst: seahaven.Instance) -> None:
    """`big_co`: Ostrander Systems (components/big_co.md), imported when built."""
    _company_builder("fixtures_src.big_co")(inst)


# Every fixture this module can build, by id, in build order; the startup
# options each blank instance is opened with; and what each one tells whoever is
# choosing between them (functional spec §3.6).
BUILDERS = {"empty": empty, "small_co": small_co, "big_co": big_co}
STARTUP: dict[str, dict[str, object]] = {
    "empty": {},
    "small_co": {"livemode": False},
    "big_co": {"livemode": False},
}
DESCRIPTIONS = {
    "empty": (
        "The schema and the sandbox account, in live mode, with no history. Start here to "
        "write history, or to test setup flows."
    ),
    "small_co": (
        "Wrenfield Labs, a two-person booking and payments tool for independent tutors, music "
        "teachers and coaches, as a test-mode Stripe account: a hand-written cast of about 45 "
        "customers from a private beta through a public launch, with renewals, a failed payment "
        "in dunning, refunds and a dispute. Good for evals that need a small account whose every "
        "customer has a story."
    ),
    "big_co": (
        "Ostrander Systems, a Denver company selling field-service software to HVAC, plumbing "
        "and electrical contractors, as a test-mode Stripe account: about 430 business customers "
        "over 18 months, from a migration off a legacy billing system through sales-led growth, "
        "with per-technician seat plans, annual contracts invoiced on terms, sales tax, "
        "renewals, upgrades, churn, dunning, refunds, disputes, credit notes and daily payouts, "
        "plus scripted loose ends and a hand-written cast of about 50 customers whose states "
        "overlap. Good for evals that need a realistic account at scale: "
        "pagination, search, aggregation and needle-in-a-haystack lookups."
    ),
}


def build(fixture_id: str, *, world: seahaven.World | None = None) -> seahaven.Fixture:
    """Freeze `fixture_id` from a blank instance at `NOW`, and return it.

    `world` is which world to freeze into, defaulting to this package's. It is
    the seam a test needs: a fixture lands in `world.fixtures_dir`, so a test
    that rebuilds one to compare it with the committed bytes hands in a world
    pointed at a temporary directory rather than moving the imported world's --
    which is a process-wide change that everything else in the run would see.

    The instance is destroyed whether the build succeeds or not, and a failure
    leaves no fixture directory behind: `freeze` publishes by rename.

    The clock is `fixed`, whatever the world's default, so the fixture's `now`
    is `NOW` exactly and a rebuild writes the same bytes (the core's own
    fixture template does the same).
    """
    into = world if world is not None else _package_world()
    with into.instance(None, now=NOW, clock_mode="fixed", startup=STARTUP[fixture_id]) as inst:
        BUILDERS[fixture_id](inst)
        return inst.freeze(fixture_id, DESCRIPTIONS[fixture_id])


def _package_world() -> seahaven.World:
    """This world, imported when a build asks for it and not before.

    `seahaven fixture freeze --run` imports this module for one function, and a
    builder should not cost a world import until it is called. Spelled through
    `world.py` rather than through the package attribute, which is a `World`
    shadowing the module of that name.
    """
    from seahaven_stripe_world.world import world

    return world


# Fixtures whose `state.sqlite` is not committed (stripe-bench decision D-017): only the small
# `fixture.yaml` sidecar is, and its `file_sha256` is the content hash a rebuild must reproduce.
# `ensure` rebuilds a missing or stale state file and checks it against that hash.
UNCOMMITTED_STATE = ("big_co",)


def recorded_sha256(fixture_dir: Path) -> str:
    """The `file_sha256` a fixture's committed `fixture.yaml` records."""
    text = (fixture_dir / "fixture.yaml").read_text(encoding="utf-8")
    match = re.search(r"^file_sha256: ([0-9a-f]{64})$", text, re.MULTILINE)
    if match is None:
        raise ValueError(f"no file_sha256 in {fixture_dir / 'fixture.yaml'}")
    return match.group(1)


def ensure(fixture_id: str, *, world: seahaven.World | None = None) -> Path:
    """Make sure `fixtures/<id>/state.sqlite` exists and is the committed build, rebuilding it
    when it is missing or stale.

    A state file whose sha256 is the committed sidecar's `file_sha256` is kept. Any other --
    missing, or left over from an earlier commit's recipe -- is rebuilt into a scratch directory;
    the rebuild must hash to `file_sha256`, or nothing is written and this raises (a stale file
    is left as it was). The sidecar itself is never rewritten, so an ensure leaves git clean.
    """
    into = world if world is not None else _package_world()
    fixture_dir = into.fixtures_dir / fixture_id
    state = fixture_dir / "state.sqlite"
    want = recorded_sha256(fixture_dir)
    if state.exists() and hashlib.sha256(state.read_bytes()).hexdigest() == want:
        return state
    with tempfile.TemporaryDirectory() as scratch:
        elsewhere = copy.copy(into)
        elsewhere.fixtures_dir = Path(scratch)
        frozen = build(fixture_id, world=elsewhere)
        got = hashlib.sha256(frozen.state_path.read_bytes()).hexdigest()
        if got != want:
            raise RuntimeError(
                f"{fixture_id}: the rebuild hashes to {got}, but fixture.yaml records {want}."
                " Regenerate it in full (rm -rf fixtures/<id> && generate.py <id>) and commit"
                " the new fixture.yaml."
            )
        # A stale file is read-only (as this writes it): replace it, never write through it.
        state.unlink(missing_ok=True)
        shutil.copyfile(frozen.state_path, state)
        state.chmod(0o444)
    return state


def main(argv: list[str], *, world: seahaven.World | None = None) -> int:
    """`python fixtures_src/generate.py [fixture-id ...]`: re-run the recipe.

    With no arguments, rebuilds every fixture in `BUILDERS` order (`empty`,
    `small_co`, `big_co`), each from its own blank instance. Prints each
    fixture's id, `now` and directory. Returns 1 for an unknown id.

    Rebuilding over committed bytes is delete-then-regenerate: `freeze` and
    `fork` both refuse to overwrite an existing directory, so remove the
    fixture's directory under `fixtures/` first.

    `--ensure <id> ...` instead restores a fixture whose state file is not
    committed (`UNCOMMITTED_STATE`), checked against its committed hash; a
    stale state file (one that does not hash to it) is rebuilt too.
    """
    if argv[:1] == ["--ensure"]:
        for fixture_id in argv[1:] or list(UNCOMMITTED_STATE):
            print(f"{fixture_id} -> {ensure(fixture_id, world=world)}")
        return 0
    wanted = argv or list(BUILDERS)
    for fixture_id in wanted:
        if fixture_id not in BUILDERS:
            print(f"no fixture named {fixture_id!r}; known: {', '.join(BUILDERS)}")
            return 1
    for fixture_id in wanted:
        frozen = build(fixture_id, world=world)
        print(f"{frozen.id} frozen at {frozen.now} -> {frozen.dir}")
    return 0


if __name__ == "__main__":
    import sys

    # Run as a script, this file's directory is on the path rather than the
    # repo root the company builders import `fixtures_src` from.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    raise SystemExit(main(sys.argv[1:]))
