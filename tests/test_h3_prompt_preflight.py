from director_v2.media_review import h3_prompt_issues


def test_rejects_negative_wording_in_compiled_visual_fields():
    args = {
        "prompt": "Interview room, no windows, plain walls.",
        "scene": "Interview room",
        "shots": [{"action": "Chen Mo sits down."}],
    }
    assert any(issue.startswith("prompt:") for issue in h3_prompt_issues(args))


def test_rejects_negative_wording_in_shot_state_and_sound_fields():
    args = {
        "prompt": "A fixed interview scene with continuous opaque wall panels.",
        "soundscape": "No music.",
        "shots": [{"start_state": "The room has no windows."}],
    }
    issues = h3_prompt_issues(args)
    assert any(issue.startswith("soundscape:") for issue in issues)
    assert any(issue.startswith("shots[0].start_state:") for issue in issues)


def test_allows_audit_metadata_and_exact_dialogue_to_keep_negative_words():
    args = {
        "prompt": "A fixed interview scene with continuous opaque wall panels.",
        "shots": [{
            "action": "Chen Mo sits down.",
            "forbidden_shortcuts": "No visible window frames.",
            "dialogue_lines": [{"text": "No, I did not send the email."}],
        }],
    }
    assert h3_prompt_issues(args) == []


def test_accepts_positive_visual_language():
    args = {
        "prompt": "An interview room enclosed by continuous opaque wall panels.",
        "scene": "A compact room with a desk and two chairs.",
        "soundscape": "Soft electrical hum from the overhead fluorescent light.",
        "shots": [{"action": "Chen Mo sits down and slides the resume across the desk."}],
    }
    assert h3_prompt_issues(args) == []
