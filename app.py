"""
Слабое звено — Flask + SocketIO сервер
"""
import os
import json
import uuid
from flask import Flask, render_template, request, jsonify, send_from_directory
from flask_socketio import SocketIO, emit, join_room, leave_room
from game_logic import Game, STATE_LOBBY, STATE_ROUND, STATE_VOTING, STATE_FINAL, STATE_GAME_OVER

app = Flask(__name__)
app.secret_key = "weakest-link-secret-key"
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="eventlet", ping_timeout=60, ping_interval=25)

# Хранилище игр
games = {}  # game_id -> Game
sid_to_game = {}  # sid -> (game_id, slot_or_'host')

QUESTIONS_DIR = os.path.join(os.path.dirname(__file__), "questions")


# ============================================================
# HTTP Routes
# ============================================================

@app.route("/")
def lobby():
    return render_template("lobby.html")


@app.route("/game/<game_id>")
def game_page(game_id):
    if game_id not in games:
        return render_template("lobby.html")
    return render_template("game.html", game_id=game_id)


@app.route("/editor")
def editor():
    return render_template("editor.html")


# --- API для вопросов ---

@app.route("/api/questions", methods=["GET"])
def list_questions():
    if not os.path.exists(QUESTIONS_DIR):
        os.makedirs(QUESTIONS_DIR, exist_ok=True)
    files = [f for f in os.listdir(QUESTIONS_DIR) if f.endswith(".json")]
    return jsonify(files)


@app.route("/api/questions/<filename>", methods=["GET"])
def get_questions(filename):
    path = os.path.join(QUESTIONS_DIR, filename)
    if not os.path.exists(path):
        return jsonify({"error": "not found"}), 404
    with open(path, "r", encoding="utf-8") as f:
        return jsonify(json.load(f))


@app.route("/api/questions/<filename>", methods=["POST"])
def save_questions(filename):
    if not filename.endswith(".json"):
        filename += ".json"
    path = os.path.join(QUESTIONS_DIR, filename)
    os.makedirs(QUESTIONS_DIR, exist_ok=True)
    data = request.get_json()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return jsonify({"ok": True})


@app.route("/api/questions/<filename>", methods=["DELETE"])
def delete_questions(filename):
    path = os.path.join(QUESTIONS_DIR, filename)
    if os.path.exists(path):
        os.remove(path)
    return jsonify({"ok": True})


@app.route("/api/games", methods=["GET"])
def list_games():
    result = []
    for gid, g in games.items():
        result.append({
            "id": g.id,
            "name": g.name,
            "state": g.state,
            "players": len([p for p in g.players.values() if p.alive]),
            "max_players": g.max_players,
            "has_password": bool(g.password),
        })
    return jsonify(result)


# ============================================================
# SocketIO Events
# ============================================================

def broadcast_state(game_id):
    """Отправить состояние всем в комнате."""
    if game_id not in games:
        return
    g = games[game_id]
    # Ведущему — полное состояние
    emit("game_state", g.to_dict(for_host=True), room=g.host_sid)
    # Игрокам — без ответов
    for slot, p in g.players.items():
        if p.connected and p.sid:
            state = g.to_dict(for_sid=p.sid)
            state["my_slot"] = slot
            state["my_token"] = p.token
            emit("game_state", state, room=p.sid)


# --- Создание и вход ---

@socketio.on("create_game")
def on_create_game(data):
    game_id = str(uuid.uuid4())[:8]
    name = data.get("name", "Игра")
    password = data.get("password", "")
    questions_file = data.get("questions_file", "sample.json")

    # Загружаем вопросы
    path = os.path.join(QUESTIONS_DIR, questions_file)
    questions = {"rounds": [], "final": []}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            questions = json.load(f)

    g = Game(game_id, name, request.sid, password=password or None, questions=questions)
    games[game_id] = g
    sid_to_game[request.sid] = (game_id, "host")
    join_room(game_id)

    emit("game_created", {"game_id": game_id, "host_token": g.host_token})
    broadcast_state(game_id)


@socketio.on("join_game")
def on_join_game(data):
    game_id = data.get("game_id")
    name = data.get("name", "Игрок")
    password = data.get("password", "")
    token = data.get("token", "")  # для переподключения

    if game_id not in games:
        emit("error", {"message": "Игра не найдена"})
        return

    g = games[game_id]

    # Проверка пароля
    if g.password and password != g.password:
        emit("error", {"message": "Неправильный пароль"})
        return

    # Переподключение по токену
    if token:
        for slot, p in g.players.items():
            if p.token == token:
                old_sid = p.sid
                if old_sid in sid_to_game:
                    del sid_to_game[old_sid]
                g.reconnect_player(slot, request.sid)
                sid_to_game[request.sid] = (game_id, slot)
                join_room(game_id)
                emit("joined", {"slot": slot, "token": p.token, "reconnected": True})
                broadcast_state(game_id)
                # Уведомляем ведущего
                emit("notification", {"message": f"🔄 {p.name} переподключился", "type": "info"}, room=g.host_sid)
                return
        emit("error", {"message": "Токен не найден. Запрос отправлен ведущему."})
        # Отправляем запрос ведущему
        req_id = str(uuid.uuid4())[:6]
        g.join_requests[req_id] = {"name": name, "sid": request.sid, "type": "reconnect_failed"}
        emit("join_request", {"req_id": req_id, "name": name, "type": "reconnect_failed"}, room=g.host_sid)
        return

    # Если игра уже идёт — запрос ведущему
    if g.state != STATE_LOBBY:
        req_id = str(uuid.uuid4())[:6]
        g.join_requests[req_id] = {"name": name, "sid": request.sid, "type": "join_mid_game"}
        emit("waiting_approval", {"message": "Запрос отправлен ведущему"})
        emit("join_request", {"req_id": req_id, "name": name, "type": "join_mid_game"}, room=g.host_sid)
        return

    # Обычный вход
    player = g.add_player(name, request.sid)
    if not player:
        emit("error", {"message": "Нет свободных слотов"})
        return

    sid_to_game[request.sid] = (game_id, player.slot)
    join_room(game_id)
    emit("joined", {"slot": player.slot, "token": player.token, "reconnected": False})
    broadcast_state(game_id)


@socketio.on("host_reconnect")
def on_host_reconnect(data):
    game_id = data.get("game_id")
    host_token = data.get("host_token")
    if game_id not in games:
        emit("error", {"message": "Игра не найдена"})
        return
    g = games[game_id]
    if g.host_token != host_token:
        emit("error", {"message": "Неверный токен ведущего"})
        return
    old_sid = g.host_sid
    if old_sid in sid_to_game:
        del sid_to_game[old_sid]
    g.host_sid = request.sid
    sid_to_game[request.sid] = (game_id, "host")
    join_room(game_id)
    emit("host_reconnected", {"game_id": game_id})
    broadcast_state(game_id)


# --- Контроль игроков (ведущий) ---

@socketio.on("approve_join")
def on_approve_join(data):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    req_id = data.get("req_id")
    slot = data.get("slot")  # в какой слот посадить
    if req_id not in g.join_requests:
        return

    req = g.join_requests.pop(req_id)
    player = g.add_player(req["name"], req["sid"], slot=slot)
    if player:
        sid_to_game[req["sid"]] = (game_id, player.slot)
        emit("joined", {"slot": player.slot, "token": player.token, "reconnected": False}, room=req["sid"])
        emit("notification", {"message": f"✅ {req['name']} добавлен в игру", "type": "success"}, room=g.host_sid)
        broadcast_state(game_id)


@socketio.on("deny_join")
def on_deny_join(data):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    req_id = data.get("req_id")
    if req_id in g.join_requests:
        req = g.join_requests.pop(req_id)
        emit("error", {"message": "Ведущий отклонил ваш запрос"}, room=req["sid"])


@socketio.on("replace_player")
def on_replace_player(data):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    slot = data.get("slot")
    new_name = data.get("name")
    req_id = data.get("req_id")

    if req_id and req_id in g.join_requests:
        req = g.join_requests.pop(req_id)
        new_player = g.replace_player(slot, req["name"], req["sid"])
        if new_player:
            sid_to_game[req["sid"]] = (game_id, slot)
            emit("joined", {"slot": slot, "token": new_player.token, "reconnected": False}, room=req["sid"])
            broadcast_state(game_id)


@socketio.on("restore_player")
def on_restore_player(data):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    slot = data.get("slot")
    p = g.restore_player(slot)
    if p:
        emit("notification", {"message": f"🔙 {p.name} возвращён в игру", "type": "info"}, room=g.host_sid)
        broadcast_state(game_id)


# --- Готовность ---

@socketio.on("player_ready")
def on_player_ready(data):
    game_id, slot = sid_to_game.get(request.sid, (None, None))
    if game_id not in games or slot == "host":
        return
    g = games[game_id]
    if slot in g.players:
        g.players[slot].ready = not g.players[slot].ready
        broadcast_state(game_id)


# --- Игровой процесс ---

@socketio.on("start_round")
def on_start_round(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    g.start_round()
    socketio.emit("round_started", {"round": g.current_round}, room=game_id)
    broadcast_state(game_id)


@socketio.on("correct")
def on_correct(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    if g.state != STATE_ROUND:
        return
    g.answer_correct()
    broadcast_state(game_id)


@socketio.on("wrong")
def on_wrong(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    if g.state != STATE_ROUND:
        return
    g.answer_wrong()
    broadcast_state(game_id)


@socketio.on("bank")
def on_bank(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    if g.state != STATE_ROUND:
        return
    banked = g.do_bank()
    if banked > 0:
        socketio.emit("banked", {"amount": banked, "player": g.current_player_slot}, room=game_id)
    broadcast_state(game_id)


@socketio.on("end_round")
def on_end_round(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    g.end_round()
    stats = g.get_round_stats()
    emit("round_stats", stats, room=g.host_sid)
    broadcast_state(game_id)


# --- Голосование ---

@socketio.on("start_voting")
def on_start_voting(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    g.start_voting()
    socketio.emit("voting_started", {}, room=game_id)
    broadcast_state(game_id)


@socketio.on("cast_vote")
def on_cast_vote(data):
    game_id, slot = sid_to_game.get(request.sid, (None, None))
    if game_id not in games or slot == "host":
        return
    g = games[game_id]
    target = data.get("target_slot")
    if target is not None:
        success = g.cast_vote(slot, target)
        if success:
            emit("notification", {"message": f"Игрок {g.players[slot].name} проголосовал", "type": "info"}, room=g.host_sid)
            # Проверяем все ли проголосовали
            if g.check_all_voted():
                socketio.emit("all_voted", {}, room=game_id)
            broadcast_state(game_id)


@socketio.on("show_votes")
def on_show_votes(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    results = g.get_vote_results()
    socketio.emit("vote_results", results, room=game_id)
    broadcast_state(game_id)


@socketio.on("revote")
def on_revote(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    g.revote()
    socketio.emit("voting_started", {"revote": True}, room=game_id)
    broadcast_state(game_id)


@socketio.on("kick_player")
def on_kick_player(data):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    slot = data.get("slot")
    kicked = g.kick_player(slot)
    if kicked:
        socketio.emit("player_kicked", {"name": kicked.name, "slot": slot}, room=game_id)
        emit("you_kicked", {}, room=kicked.sid)
        broadcast_state(game_id)


# --- Финал ---

@socketio.on("start_final")
def on_start_final(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    g.start_final_manually()
    socketio.emit("final_started", {"finalists": g.finalists}, room=game_id)
    broadcast_state(game_id)


@socketio.on("final_correct")
def on_final_correct(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    g.final_answer(True)
    winner = g.check_final_winner()
    if winner is not None:
        result = g.end_game(winner)
        socketio.emit("game_over", result, room=game_id)
    broadcast_state(game_id)


@socketio.on("final_wrong")
def on_final_wrong(data=None):
    game_id, role = sid_to_game.get(request.sid, (None, None))
    if role != "host" or game_id not in games:
        return
    g = games[game_id]
    g.final_answer(False)
    winner = g.check_final_winner()
    if winner is not None:
        result = g.end_game(winner)
        socketio.emit("game_over", result, room=game_id)
    broadcast_state(game_id)


# --- WebRTC Signaling ---

@socketio.on("webrtc_offer")
def on_offer(data):
    target_sid = data.get("target_sid")
    if target_sid:
        emit("webrtc_offer", {
            "offer": data.get("offer"),
            "from_sid": request.sid
        }, to=target_sid)


@socketio.on("webrtc_answer")
def on_answer(data):
    target_sid = data.get("target_sid")
    if target_sid:
        emit("webrtc_answer", {
            "answer": data.get("answer"),
            "from_sid": request.sid
        }, to=target_sid)


@socketio.on("webrtc_ice")
def on_ice(data):
    target_sid = data.get("target_sid")
    if target_sid:
        emit("webrtc_ice", {
            "candidate": data.get("candidate"),
            "from_sid": request.sid
        }, to=target_sid)


# --- Мут / Камера ---

@socketio.on("toggle_mute")
def on_toggle_mute(data=None):
    game_id, slot = sid_to_game.get(request.sid, (None, None))
    if game_id not in games:
        return
    g = games[game_id]
    if slot == "host":
        return
    if slot in g.players:
        g.players[slot].muted = not g.players[slot].muted
        broadcast_state(game_id)


@socketio.on("toggle_camera")
def on_toggle_camera(data=None):
    game_id, slot = sid_to_game.get(request.sid, (None, None))
    if game_id not in games:
        return
    g = games[game_id]
    if slot == "host":
        return
    if slot in g.players:
        g.players[slot].camera_off = not g.players[slot].camera_off
        broadcast_state(game_id)


# --- Отключение ---

@socketio.on("disconnect")
def on_disconnect():
    info = sid_to_game.pop(request.sid, None)
    if not info:
        return
    game_id, slot = info
    if game_id not in games:
        return
    g = games[game_id]
    if slot == "host":
        # Ведущий отключился — но игра остается
        socketio.emit("notification", {"message": "⚠️ Ведущий отключился", "type": "warning"}, room=game_id)
    elif slot in g.players:
        g.players[slot].connected = False
        socketio.emit("notification", {
            "message": f"⚠️ {g.players[slot].name} отключился",
            "type": "warning"
        }, room=game_id)
        broadcast_state(game_id)


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5000, debug=True)
