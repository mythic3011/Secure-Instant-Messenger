from __future__ import annotations

import ast
from pathlib import Path


def test_fetched_bundle_paths_do_not_decode_or_verify_outside_trust_gate() -> None:
    client = Path(__file__).resolve().parents[2] / "client"
    gate = "validate_decode_and_bind_peer_bundle"
    callback = f"{gate}_fn"
    for path, expected_calls in (
        ("use_cases/send_message.py", 1),
        ("ui/app.py", 0),
        ("application/chat.py", 1),
        ("application/websocket.py", 2),
    ):
        tree = ast.parse((client / path).read_text())
        nodes = list(ast.walk(tree))
        for node in nodes:
            if isinstance(node, ast.Attribute):
                assert node.attr != "verify_key_bundle", path
                if isinstance(node.value, ast.Name) and node.value.id == "peer_bundle":
                    assert node.attr not in {"identity_pub_b64", "dh_pub_b64", "key_sig_b64"}, path
            if isinstance(node, ast.Name):
                assert node.id != "verify_key_bundle", path

        calls = [node for node in nodes if isinstance(node, ast.Call)]
        if path == "ui/app.py":
            # The UI injects the real gate into the history handler.
            assert any(
                isinstance(call.func, ast.Name)
                and call.func.id == "process_fetched_history_envelope"
                and any(
                    kw.arg == callback and isinstance(kw.value, ast.Name) and kw.value.id == gate
                    for kw in call.keywords
                )
                for call in calls
            ), path
            continue

        target = callback if path.startswith("application/") else gate
        assert (
            sum(isinstance(call.func, ast.Name) and call.func.id == target for call in calls)
            == expected_calls
        ), path
