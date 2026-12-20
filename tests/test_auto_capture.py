from uuid import uuid4

import numpy as np
from PIL import Image
import pytest

from app.capture.monitor import CandidateEngine, frame_features


def page(seed):
    return Image.fromarray(np.random.default_rng(seed).integers(0, 256, (64, 64), dtype=np.uint8))


def save(engine, decision):
    assert decision is not None
    cid = str(uuid4())
    engine.commit(decision, cid)
    return cid


def test_visual_stability_animation_waste_and_history():
    engine = CandidateEngine()
    first, second, third = [page(i) for i in range(3)]
    assert engine.sample(first, 0) is None
    assert engine.sample(first, 1.5) is None
    assert engine.sample(second, 3) is None
    assert engine.sample(third, 4.5) is None
    assert engine.sample(Image.new("L", (64, 64), 0), 6) is None
    assert engine.sample(second, 7.5) is None
    proposal = engine.sample(second, 9)
    assert proposal.trigger == "visual"
    cid = save(engine, proposal)
    engine.close_candidate(cid)
    engine.remember(frame_features(first))
    assert engine.sample(first, 30) is None
    assert engine.sample(first, 31.5) is None
    assert engine.sample(second, 33) is None
    assert engine.sample(second, 34.5) is None
    assert engine.count == 1


@pytest.mark.parametrize("speech_first", [False, True])
def test_fusion_in_place_and_cooldown(speech_first):
    engine = CandidateEngine()
    a, b, c = [page(i) for i in range(3)]
    engine.sample(a, 0)
    if speech_first:
        assert engine.speech("Please REMEMBER this formula", 0.5) is None
        first = engine.sample(a, 1.5)
        assert first.trigger == "speech"
        cid = save(engine, first)
        assert engine.sample(b, 3) is None
        fusion = engine.sample(b, 4.5)
    else:
        engine.sample(a, 1.5)
        engine.sample(b, 3)
        first = engine.sample(b, 4.5)
        assert first.trigger == "visual"
        cid = save(engine, first)
        fusion = engine.speech("注意看这张图", 14.5)
    assert fusion.trigger == "both" and fusion.existing_id == cid
    engine.commit(fusion, cid)
    assert engine.count == 1 and len(engine.history) == 1
    assert engine.sample(c, 15) is None
    assert engine.sample(c, 16.5) is None  # pure visual cooldown
    assert engine.speech("key point", 17) is None
    proposal = engine.sample(c, 18)
    assert proposal.trigger == "both"  # speech shortens cooldown
    save(engine, proposal)
    assert engine.count == 2


def test_speech_window_and_limit_preserve_lesson_history():
    engine = CandidateEngine()
    a = page(0)
    assert engine.speech("unremembered key points", 0) is None
    engine.sample(a, 0)
    assert engine.sample(a, 1.5) is None
    engine.speech("重点", 2)
    assert engine.sample(a, 13) is None
    for index in range(60):
        image = page(index + 10)
        now = 20 + 30 * index
        engine.sample(image, now)
        proposal = engine.sample(image, now + 1.5)
        cid = save(engine, proposal)
    assert engine.count == 60
    upgrade = engine.speech("this diagram", now + 2)
    assert upgrade.existing_id == cid
    engine.commit(upgrade, cid)
    engine.reset_signals()
    engine.sample(a, now + 30)
    engine.speech("记住", now + 30.1)
    assert engine.sample(a, now + 31.5) is None
    assert engine.count == 60 and len(engine.history) == 60
