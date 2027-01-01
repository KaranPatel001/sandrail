"""Added for Sandrail: a bar that stops early, which the project's own test doesn't try."""

import io

import pytest

import click._termui_impl


@pytest.mark.parametrize(("min_steps", "done"), [(1, 10), (7, 10), (7, 14), (25, 3)])
def test_a_bar_that_stops_early_shows_the_steps_that_were_done(monkeypatch, min_steps, done):
    monkeypatch.setattr(click._termui_impl, "isatty", lambda _: True)
    stream = io.StringIO()
    with click.progressbar(length=20, show_pos=True, update_min_steps=min_steps, file=stream) as bar:
        for _ in range(done):
            bar.update(1)
    assert bar.pos == done
    assert not bar.finished
    assert f"{done}/20" in stream.getvalue()
    assert "20/20" not in stream.getvalue()
