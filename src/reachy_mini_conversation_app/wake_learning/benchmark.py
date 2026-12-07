"""Compare wake heads on the fixed test days (``reachy-wake-benchmark``): the same days, the same names, for each.

For each head next to the main model it prints, at the head's own threshold and at the threshold that fires no
more than the live pair: every name caught, the household's confirmed calls, the wakes he answered (which the
live pair catches by construction), the names only the speech model found, and fires per day. Read-only but for
the score cache and, the first time, fixing the test days; it uses the night's labels and asks no speech server.
"""

import json
import argparse
from typing import Any
from pathlib import Path

from reachy_mini_conversation_app.config import config
from reachy_mini_conversation_app.wake_learning.store import (
    WakeLearningStore,
    wake_features_directory,
    wake_learning_directory,
)
from reachy_mini_conversation_app.wake_learning.nightly import (
    MAIN_HEAD,
    Head,
    DayScores,
    DayMoments,
    BenchResult,
    NightSettings,
    day_runs,
    score_day,
    day_moments,
    bench_result,
    beats_on_test,
    choose_threshold,
    ensure_test_days,
)
from reachy_mini_conversation_app.wake_learning.feature_log import allow_open_files


def compare(settings: NightSettings, names: list[str]) -> list[dict[str, Any]]:
    """Return each head's results on the test days (the live pair's first), at its own and at a matched threshold."""
    store = settings.store
    answers = store.answers()
    days = [day for day in store.days() if day < settings.today.isoformat()]
    test_days = ensure_test_days(store, days)
    live, shadow = store.live(), store.shadow()
    known = {record.name: record.threshold for record in (live, shadow) if record is not None}
    heads = [Head(settings.model_dir / MAIN_HEAD)] + [Head(store.heads / f"{name}.onnx") for name in names]
    main = heads[0].name
    test: list[tuple[DayScores, DayMoments]] = []
    for day in test_days:
        runs = day_runs(settings, day)
        labels = store.root / "labels" / f"{day}.json"
        if not runs or not labels.is_file():
            continue
        events = store.events(day)
        test.append((score_day(runs, heads, store.root / "scores" / day),
                     day_moments(events, json.loads(labels.read_text()), answers)))  # fmt: skip
    live_name = live.name if live else None
    live_result = bench_result(test, main, settings.main_threshold, live_name, live.threshold if live else 1.0)
    rows: list[dict[str, Any]] = [{"head": f"{live_name} (live)", "threshold": live.threshold if live else None,
                                   "days": len(test), **live_result.as_json()}]  # fmt: skip
    for name in names:
        if name == live_name:
            continue
        own = known.get(name)
        if own is not None:
            rows.append(_row(name, own, bench_result(test, main, settings.main_threshold, name, own), live_result))
        choice = choose_threshold(test, main, settings.main_threshold, name, live_result.all.fires_per_day)
        if choice is not None and choice[0] != own:
            rows.append(_row(name, choice[0], bench_result(test, main, settings.main_threshold, name, choice[0]),
                             live_result, matched=True))  # fmt: skip
    return rows


def _row(name: str, threshold: float, result: BenchResult, live: BenchResult, matched: bool = False) -> dict[str, Any]:
    label = f"{name} (fires matched to live)" if matched else name
    return {"head": label, "threshold": threshold, **result.as_json(), "beats_live": beats_on_test(result, live)}


def main() -> None:
    """Print the comparison for the heads named, or the live, shadow and every kept head."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("heads", nargs="*", help="head names under wake-learning/models/heads")
    arguments = parser.parse_args()
    allow_open_files()
    store = WakeLearningStore(wake_learning_directory())
    settings = NightSettings(
        store=store,
        features_dir=wake_features_directory(),
        model_dir=Path(config.LOCAL_ACOUSTIC_WAKE_MODEL_DIR or ".").expanduser(),
        main_threshold=config.LOCAL_ACOUSTIC_WAKE_THRESHOLD,
        trainer_python=None,
    )
    names = arguments.heads or sorted(path.stem for path in store.heads.glob("*.onnx"))
    for row in compare(settings, names):
        print(json.dumps(row))


if __name__ == "__main__":
    main()
