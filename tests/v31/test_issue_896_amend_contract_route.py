"""#896: `office amend T1 --contract --as ...` silently dropped `--as`.

The chosen behavior is refusal: a route is not part of a contract amendment, so the amendment
is refused before anything is recorded (no amendment row, no plan version, no route change) and
points to `office amend route`, which keeps its own quote and restart semantics.
"""
from __future__ import annotations


def test_every_amend_flag_is_either_route_kept_or_refused_by_amend_route():
    """A flag added to `office amend` must be classified here, or it would be dropped by `amend route`."""
    import argparse

    from office import cli

    def options(parser):
        return {opt for a in parser._actions if not isinstance(a, argparse._HelpAction) for opt in a.option_strings
                if opt.startswith("--")}

    top = cli._parser()
    (sub,) = [a for a in top._actions if isinstance(a, argparse._SubParsersAction)]
    global_flags = options(top)  # the shared --run/--state-dir/... flags every subcommand inherits
    amend_specific = options(sub.choices["amend"]) - global_flags
    assert amend_specific - {"--as", "--quote", "--restart", "--auto"} == set(cli._ROUTE_AMEND_ONLY_FLAGS.values())