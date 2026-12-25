"""Blackjack edge-case regression tests (deck exhaustion, refunds, payouts, config)."""
from __future__ import annotations

from pathlib import Path
from time import time

import pytest

from quickquip.games.blackjack import BlackjackGame, _BJPlayer, _BJSession
from quickquip.games.config import BlackjackConfig
from quickquip.games.economy import GameEconomyStore


def _make_economy(tmp_path: Path) -> GameEconomyStore:
    store = GameEconomyStore(tmp_path / "economy.db")
    store.add_gold("u1", "g1", 1000)
    store.add_gold("u2", "g1", 1000)
    return store


def test_blackjack_config_clamps_max_players():
    assert BlackjackConfig(max_players=0).max_players == 1
    assert BlackjackConfig(max_players=-5).max_players == 1
    assert BlackjackConfig(max_players=50).max_players == 20
    assert BlackjackConfig.from_dict({"max_players": 0}).max_players == 1
    assert BlackjackConfig.from_dict({"max_players": 99}).max_players == 20
    assert BlackjackConfig.from_dict({"max_players": 6}).max_players == 6
    with pytest.raises(ValueError, match="max_players"):
        BlackjackConfig(max_players=True)


def test_blackjack_reshuffles_when_deck_exhausted():
    game = BlackjackGame()
    game.start("g1", "u1", "100")
    session = game._sessions["g1"]
    session.deck = ["♠2", "♠3", "♠4", "♠5"]
    session.deck_pos = 4

    drawn = game._draw_card(session)
    assert isinstance(drawn, str) and len(drawn) >= 2
    assert len(session.deck) == 52
    assert session.deck_pos == 1


def test_blackjack_settle_clears_session_and_refunds_before_payout(tmp_path: Path, monkeypatch):
    economy = _make_economy(tmp_path)
    game = BlackjackGame(economy=economy)
    game.start("g1", "u1", "200")
    join = game.process("g1", "u2", "入场 150", time())
    assert join is not None
    game._sessions["g1"].deck = ["♠2", "♥3", "♦4", "♣5", "♠6", "♥7", "♦8", "♣9"]
    game._sessions["g1"].deck_pos = 0
    game.process("g1", "u1", "开局", time())
    assert game.is_active("g1")
    assert economy.get_balance("u1", "g1")["gold"] == 800
    assert economy.get_balance("u2", "g1")["gold"] == 850

    def boom(_group_id, _uids):
        raise RuntimeError("display failure")

    monkeypatch.setattr("quickquip.games.blackjack.display_names", boom)
    with pytest.raises(RuntimeError, match="display failure"):
        game.process("g1", "u1", "结束", time())
    assert not game.is_active("g1")
    assert economy.get_balance("u1", "g1")["gold"] == 1000
    assert economy.get_balance("u2", "g1")["gold"] == 1000


def test_blackjack_waiting_timeout_cancels_and_refunds_bets(tmp_path: Path):
    economy = _make_economy(tmp_path)
    game = BlackjackGame(economy=economy, config=BlackjackConfig(timeout_seconds=60))

    now = time()
    game.start("g1", "u1", "200")
    join = game.process("g1", "u2", "入场 150", now)
    assert join is not None
    assert economy.get_balance("u1", "g1")["gold"] == 800
    assert economy.get_balance("u2", "g1")["gold"] == 850

    result = game.process("g1", "u1", "hi", now + 120)
    assert result is not None
    assert result.finished is True
    assert result.rule_name == "blackjack_cancel"
    assert not game.is_active("g1")
    assert economy.get_balance("u1", "g1")["gold"] == 1000
    assert economy.get_balance("u2", "g1")["gold"] == 1000


def test_blackjack_rejects_start_and_join_when_deduct_gold_fails(tmp_path: Path, monkeypatch):
    economy = _make_economy(tmp_path)
    game = BlackjackGame(economy=economy)
    monkeypatch.setattr(economy, "deduct_gold", lambda *_args: False)

    start_reply = game.start("g1", "u1", "100")
    assert "金币不足" in start_reply
    assert not game.is_active("g1")

    # Put a real session in place and ensure join also checks deduct_gold return value.
    game._sessions["g1"] = _BJSession(
        players=[_BJPlayer(user_id="u1", bet=100)],
        expires_at=time() + 90,
        started_by="u1",
        champ_bet=100,
    )
    join_result = game.process("g1", "u2", "入场 100", time())
    assert join_result is not None
    assert "金币不足" in join_result.reply
    assert [p.user_id for p in game._sessions["g1"].players] == ["u1"]


def test_blackjack_natural_bj_pays_3_to_2_when_dealer_busts(tmp_path: Path):
    economy = _make_economy(tmp_path)
    economy.add_gold("u3", "g1", 1000)
    game = BlackjackGame(economy=economy)
    economy.deduct_gold("u1", "g1", 100)
    economy.deduct_gold("u2", "g1", 100)
    economy.deduct_gold("u3", "g1", 100)

    session = _BJSession(
        players=[
            _BJPlayer(user_id="u1", bet=100, cards=["♠A", "♠K"], stood=True),
            _BJPlayer(user_id="u2", bet=100, cards=["♥9", "♥9"], stood=True),
            _BJPlayer(user_id="u3", bet=100, cards=["♣7", "♣7", "♣7"], stood=True),
        ],
        dealer_cards=["♦10", "♦6"],
        deck=["♣10"],
        deck_pos=0,
        playing=True,
        expires_at=time() + 90,
        started_by="u1",
        champ_bet=100,
    )
    game._sessions["g1"] = session

    result = game._settle("g1", session, "test")
    assert result.finished is True
    assert not game.is_active("g1")
    # u1: natural 2-card 21 -> 3:2 payout (1000 - 100 + 250 = 1150)
    assert economy.get_balance("u1", "g1")["gold"] == 1150
    # u2: ordinary 18 -> 1:1 payout (1000 - 100 + 200 = 1100)
    assert economy.get_balance("u2", "g1")["gold"] == 1100
    # u3: 3-card 21 (not natural blackjack) -> 1:1 payout (1000 - 100 + 200 = 1100)
    assert economy.get_balance("u3", "g1")["gold"] == 1100
    assert "+150" in result.reply
