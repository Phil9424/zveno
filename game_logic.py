"""
Слабое звено — Игровая логика
"""
import uuid
import time
import random
from collections import defaultdict


CHAIN = [1000, 2000, 5000, 10000, 20000, 30000, 40000, 50000]

# Состояния игры
STATE_LOBBY = "lobby"
STATE_ROUND = "round"
STATE_ROUND_END = "round_end"
STATE_VOTING = "voting"
STATE_VOTE_RESULTS = "vote_results"
STATE_FINAL = "final"
STATE_GAME_OVER = "game_over"


class Player:
    def __init__(self, name, sid, slot, token=None):
        self.name = name
        self.sid = sid
        self.slot = slot  # 0-based position
        self.token = token or str(uuid.uuid4())[:8]
        self.ready = False
        self.alive = True  # не выбыл
        self.connected = True
        self.muted = False
        self.camera_off = False
        # Статистика за раунд
        self.round_banked = 0
        self.round_correct = 0
        self.round_wrong = 0
        self.round_lost = 0  # деньги потерянные (цепочка сброшена)
        self.round_fails = []  # на каких вопросах облажался
        # Голос
        self.vote = None

    def reset_round_stats(self):
        self.round_banked = 0
        self.round_correct = 0
        self.round_wrong = 0
        self.round_lost = 0
        self.round_fails = []
        self.vote = None

    def to_dict(self, for_host=False):
        d = {
            "name": self.name,
            "slot": self.slot,
            "ready": self.ready,
            "alive": self.alive,
            "connected": self.connected,
            "muted": self.muted,
            "camera_off": self.camera_off,
            "vote": self.vote,
        }
        if for_host:
            d["token"] = self.token
            d["sid"] = self.sid
            d["round_banked"] = self.round_banked
            d["round_correct"] = self.round_correct
            d["round_wrong"] = self.round_wrong
            d["round_lost"] = self.round_lost
            d["round_fails"] = self.round_fails
        return d


class Game:
    def __init__(self, game_id, name, host_sid, password=None, questions=None):
        self.id = game_id
        self.name = name
        self.host_sid = host_sid
        self.host_token = str(uuid.uuid4())[:8]
        self.password = password
        self.state = STATE_LOBBY
        self.players = {}  # slot -> Player
        self.max_players = 9

        # Вопросы
        self.questions = questions or {"rounds": [], "final": []}
        self.current_round = 0
        self.question_index = 0
        self.current_question = None

        # Цепочка и банк
        self.chain_level = 0  # индекс в CHAIN
        self.round_bank = 0
        self.total_bank = 0

        # Таймер
        self.round_time = 150  # 2:30 в секундах
        self.round_start_time = None
        self.round_paused = False

        # Текущий игрок
        self.current_player_slot = 0
        self.first_player_slot = 0  # кто начинает раунд

        # Запросы на вход
        self.join_requests = {}  # request_id -> {name, sid, password}

        # Кикнутые (можно вернуть)
        self.kicked_players = []  # список Player объектов

        # Финал
        self.finalists = []  # [slot1, slot2]
        self.final_scores = {}  # slot -> goals
        self.final_misses = {}
        self.final_current = 0  # 0 или 1 (индекс в finalists)
        self.final_round_num = 0  # номер пары вопросов
        self.final_questions_used = []

    def get_alive_players(self):
        """Возвращает живых игроков в порядке слотов."""
        return sorted(
            [p for p in self.players.values() if p.alive],
            key=lambda p: p.slot
        )

    def get_alive_slots(self):
        return [p.slot for p in self.get_alive_players()]

    def add_player(self, name, sid, slot=None):
        """Добавить игрока. Возвращает Player или None."""
        if len([p for p in self.players.values() if p.alive]) >= self.max_players:
            return None
        if slot is None:
            used = set(self.players.keys())
            for s in range(self.max_players):
                if s not in used:
                    slot = s
                    break
            if slot is None:
                return None
        player = Player(name, sid, slot)
        self.players[slot] = player
        return player

    def remove_player(self, slot):
        if slot in self.players:
            p = self.players[slot]
            p.alive = False
            p.connected = False
            self.kicked_players.append(p)
            return p
        return None

    def reconnect_player(self, slot, new_sid):
        """Переподключение игрока по слоту."""
        if slot in self.players:
            p = self.players[slot]
            p.sid = new_sid
            p.connected = True
            return p
        return None

    def replace_player(self, slot, new_name, new_sid):
        """Заменить игрока в слоте новым."""
        if slot in self.players:
            old = self.players[slot]
            new_player = Player(new_name, new_sid, slot)
            new_player.alive = old.alive
            self.players[slot] = new_player
            return new_player
        return None

    def restore_player(self, slot, new_sid=None):
        """Вернуть кикнутого игрока."""
        for i, p in enumerate(self.kicked_players):
            if p.slot == slot:
                p.alive = True
                p.connected = True
                if new_sid:
                    p.sid = new_sid
                self.players[slot] = p
                self.kicked_players.pop(i)
                return p
        return None

    # --- Раунд ---

    def start_round(self):
        self.current_round += 1
        self.question_index = 0
        self.chain_level = 0
        self.round_bank = 0
        self.round_start_time = time.time()

        for p in self.players.values():
            p.reset_round_stats()

        # Определяем стартового игрока
        alive = self.get_alive_slots()
        if not alive:
            return
        # Первый раунд — слот 0 (или первый живой)
        if self.current_round == 1:
            self.current_player_slot = alive[0]
        else:
            # Начинает тот, кого считают сильным звеном (больше всех в банк)
            # Или первый живой, если нет статистики
            self.current_player_slot = alive[0]
        self.first_player_slot = self.current_player_slot

        self.state = STATE_ROUND
        self._load_next_question()

    def _load_next_question(self):
        rounds = self.questions.get("rounds", [])
        # Ищем вопросы для текущего раунда
        round_data = None
        for r in rounds:
            if r.get("round") == self.current_round:
                round_data = r
                break
        # Если нет вопросов для этого раунда, берём последний доступный
        if not round_data and rounds:
            round_data = rounds[-1]

        if round_data and self.question_index < len(round_data.get("questions", [])):
            q = round_data["questions"][self.question_index]
            self.current_question = q
        else:
            self.current_question = {"question": "Вопросы закончились", "answer": "—"}

    def get_time_left(self):
        if self.round_start_time is None:
            return self.round_time
        elapsed = time.time() - self.round_start_time
        return max(0, self.round_time - elapsed)

    def do_bank(self):
        """Игрок кричит «Банк!» перед ответом."""
        if self.chain_level > 0:
            banked = CHAIN[self.chain_level - 1]
            self.round_bank += banked
            # Записываем кто забанкил
            if self.current_player_slot in self.players:
                self.players[self.current_player_slot].round_banked += banked
            self.chain_level = 0
            return banked
        return 0

    def answer_correct(self):
        """Правильный ответ."""
        if self.current_player_slot in self.players:
            self.players[self.current_player_slot].round_correct += 1

        if self.chain_level < len(CHAIN):
            self.chain_level += 1

        self.question_index += 1
        self._advance_player()
        self._load_next_question()

    def answer_wrong(self):
        """Неправильный ответ — цепочка сбрасывается."""
        if self.current_player_slot in self.players:
            p = self.players[self.current_player_slot]
            p.round_wrong += 1
            # Потери считаются, только если цепочка > 0
            if self.chain_level > 0:
                lost = CHAIN[self.chain_level - 1]
                p.round_lost += lost
                p.round_fails.append({
                    "question": self.current_question.get("question", "") if self.current_question else "",
                    "chain_value": lost
                })

        self.chain_level = 0
        self.question_index += 1
        self._advance_player()
        self._load_next_question()

    def _advance_player(self):
        """Переход хода к следующему живому игроку."""
        alive = self.get_alive_slots()
        if not alive:
            return
        try:
            idx = alive.index(self.current_player_slot)
            self.current_player_slot = alive[(idx + 1) % len(alive)]
        except ValueError:
            self.current_player_slot = alive[0]

    def end_round(self):
        """Завершение раунда."""
        # Добавляем текущую цепочку в банк (если есть)
        # По правилам ТВ — цепочка НЕ добавляется в банк при окончании времени,
        # но мы можем добавить, если ведущий нажмёт банк до окончания
        self.total_bank += self.round_bank
        self.state = STATE_ROUND_END

    def get_round_stats(self):
        """Статистика раунда для ведущего."""
        alive = self.get_alive_players()
        stats = {
            "most_banked": None,
            "most_correct": None,
            "most_lost": None,
            "most_wrong": None,
            "players": []
        }
        max_banked = -1
        max_correct = -1
        max_lost = -1
        max_wrong = -1

        for p in alive:
            ps = {
                "name": p.name,
                "slot": p.slot,
                "banked": p.round_banked,
                "correct": p.round_correct,
                "wrong": p.round_wrong,
                "lost": p.round_lost,
                "fails": p.round_fails,
            }
            stats["players"].append(ps)
            if p.round_banked > max_banked:
                max_banked = p.round_banked
                stats["most_banked"] = p.name
            if p.round_correct > max_correct:
                max_correct = p.round_correct
                stats["most_correct"] = p.name
            if p.round_lost > max_lost and p.round_lost > 0:
                max_lost = p.round_lost
                stats["most_lost"] = p.name
            if p.round_wrong > max_wrong and p.round_wrong > 0:
                max_wrong = p.round_wrong
                stats["most_wrong"] = p.name

        return stats

    # --- Голосование ---

    def start_voting(self):
        self.state = STATE_VOTING
        for p in self.players.values():
            p.vote = None

    def cast_vote(self, voter_slot, target_slot):
        """Игрок голосует. Нельзя за себя."""
        if voter_slot == target_slot:
            return False
        if voter_slot in self.players and target_slot in self.players:
            voter = self.players[voter_slot]
            target = self.players[target_slot]
            if voter.alive and target.alive:
                voter.vote = target_slot
                return True
        return False

    def all_voted(self):
        alive = self.get_alive_players()
        # В первом раунде можно пропустить
        if self.current_round == 1:
            return all(p.vote is not None for p in alive if p.vote is not None) and \
                   len([p for p in alive if p.vote is not None]) > 0
        return all(p.vote is not None for p in alive)

    def check_all_voted(self):
        """Проверяем, все ли проголосовали (учитывая правила)."""
        alive = self.get_alive_players()
        if self.current_round == 1:
            # В 1 раунде голосование необязательно, считаем когда хоть кто-то голосовал
            voted_count = sum(1 for p in alive if p.vote is not None)
            return voted_count == len(alive)  # но ведущий может форсировать
        return all(p.vote is not None for p in alive)

    def get_vote_results(self):
        """Результаты голосования."""
        votes = defaultdict(list)
        for p in self.get_alive_players():
            if p.vote is not None:
                votes[p.vote].append(p.name)
        results = {}
        for slot, voters in votes.items():
            if slot in self.players:
                results[slot] = {
                    "name": self.players[slot].name,
                    "votes": len(voters),
                    "voters": voters
                }
        self.state = STATE_VOTE_RESULTS
        return results

    def revote(self):
        """Переголосование."""
        for p in self.players.values():
            p.vote = None
        self.state = STATE_VOTING

    def kick_player(self, slot):
        """Ведущий кикает игрока."""
        p = self.remove_player(slot)
        alive = self.get_alive_players()
        if len(alive) <= 2:
            self._start_final()
        else:
            self.state = STATE_LOBBY  # возвращаемся в "подготовку" к новому раунду
        return p

    # --- Финал ---

    def _start_final(self):
        alive = self.get_alive_players()
        if len(alive) != 2:
            return
        # Кто начинает — тот, у кого слот поменьше
        alive_sorted = sorted(alive, key=lambda p: p.slot)
        self.finalists = [alive_sorted[0].slot, alive_sorted[1].slot]
        self.final_scores = {self.finalists[0]: 0, self.finalists[1]: 0}
        self.final_misses = {self.finalists[0]: 0, self.finalists[1]: 0}
        self.final_current = 0
        self.final_round_num = 0
        self.final_questions_used = []
        self.state = STATE_FINAL
        self._load_final_question()

    def start_final_manually(self):
        """Ведущий вручную запускает финал."""
        self._start_final()

    def _load_final_question(self):
        finals = self.questions.get("final", [])
        available = [q for i, q in enumerate(finals) if i not in self.final_questions_used]
        if available:
            q = random.choice(available)
            idx = finals.index(q)
            self.final_questions_used.append(idx)
            self.current_question = q
        else:
            self.current_question = {"question": "Вопросы закончились", "answer": "—", "difficulty": 1}

    def get_final_current_slot(self):
        if self.finalists:
            return self.finalists[self.final_current]
        return None

    def final_answer(self, correct):
        """Ответ в финале."""
        slot = self.get_final_current_slot()
        if slot is None:
            return

        if correct:
            self.final_scores[slot] = self.final_scores.get(slot, 0) + 1
        else:
            self.final_misses[slot] = self.final_misses.get(slot, 0) + 1

        # Переход к другому финалисту
        self.final_current = 1 - self.final_current
        if self.final_current == 0:
            self.final_round_num += 1

        self._load_final_question()

    def check_final_winner(self):
        """Проверка математической победы."""
        if len(self.finalists) != 2:
            return None

        s0, s1 = self.finalists
        g0, g1 = self.final_scores.get(s0, 0), self.final_scores.get(s1, 0)
        m0, m1 = self.final_misses.get(s0, 0), self.final_misses.get(s1, 0)

        total_rounds = 5  # Стандарт: 5 пар вопросов
        rounds_played_0 = g0 + m0
        rounds_played_1 = g1 + m1

        # Проверяем досрочную победу (пенальти)
        # После каждой пары: если разрыв непреодолим
        if rounds_played_0 == rounds_played_1:  # оба ответили одинаковое кол-во
            remaining_0 = total_rounds - rounds_played_0
            remaining_1 = total_rounds - rounds_played_1
            # Если один не может догнать другого
            if g0 > g1 + remaining_1 and remaining_1 >= 0:
                return s0
            if g1 > g0 + remaining_0 and remaining_0 >= 0:
                return s1

        # Если обе стороны отыграли 5 вопросов
        if rounds_played_0 >= total_rounds and rounds_played_1 >= total_rounds:
            if g0 > g1:
                return s0
            elif g1 > g0:
                return s1
            # Ничья — продолжаем (sudden death)

        return None

    def end_game(self, winner_slot):
        self.state = STATE_GAME_OVER
        return {
            "winner": self.players[winner_slot].name if winner_slot in self.players else "?",
            "winner_slot": winner_slot,
            "total_bank": self.total_bank,
        }

    # --- Сериализация ---

    def to_dict(self, for_sid=None, for_host=False):
        """Полное состояние игры для клиента."""
        is_host = for_sid == self.host_sid or for_host
        players_list = []
        for slot in sorted(self.players.keys()):
            p = self.players[slot]
            pd = p.to_dict(for_host=is_host)
            pd["is_current"] = (slot == self.current_player_slot) and self.state == STATE_ROUND
            players_list.append(pd)

        d = {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "players": players_list,
            "current_round": self.current_round,
            "chain_level": self.chain_level,
            "chain_values": CHAIN,
            "chain_current_value": CHAIN[self.chain_level - 1] if self.chain_level > 0 else 0,
            "round_bank": self.round_bank,
            "total_bank": self.total_bank,
            "time_left": self.get_time_left() if self.state == STATE_ROUND else self.round_time,
            "current_player_slot": self.current_player_slot,
            "has_password": bool(self.password),
        }

        # Вопрос
        if self.current_question:
            d["question"] = self.current_question.get("question", "")
            if is_host:
                d["answer"] = self.current_question.get("answer", "")

        # Финал
        if self.state == STATE_FINAL:
            d["finalists"] = self.finalists
            d["final_scores"] = self.final_scores
            d["final_misses"] = self.final_misses
            d["final_current"] = self.get_final_current_slot()

        if is_host:
            d["host_token"] = self.host_token
            d["kicked_players"] = [
                {"name": p.name, "slot": p.slot, "token": p.token}
                for p in self.kicked_players
            ]
            d["join_requests"] = self.join_requests

        return d
