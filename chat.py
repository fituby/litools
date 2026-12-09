from datetime import datetime, timedelta
from dateutil import tz
import time
from threading import Lock
import re
import sys
from collections import defaultdict
from typing import DefaultDict, Dict
import html
import hashlib
import json
from api import ApiType
from elements import Reason, TournType, delta_s, log, log_exception, get_notes, add_note
from elements import load_mod_log, load_timeout_log, get_mod_log, add_timeout_msg
from elements import ModActionType, ModAction, UserData
from chat_message import Message
from chat_tournament import Tournament
from database import Messages, Chats, db
from consts import *


sys.setrecursionlimit(9999)


tournament_teams = [
    "lichess-swiss",
    "lichess-antichess",
    "lichess-atomic",
    "lichess-chess960",
    "lichess-crazyhouse",
    "lichess-horde",
    "lichess-king-of-the-hill",
    "lichess-racing-kings",
    "lichess-three-check",
] + CHAT_EXTRA_TEAMS

arena_tournament_page = "https://lichess.org/tournament/"
swiss_tournament_page = "https://lichess.org/swiss/"


class ChatInfo:
    def __init__(self, tourn_id, t_type=TournType.Unknown, name=None, url=None, startsAt=None):
        self.id = tourn_id
        self.t_type = t_type
        self.name = name
        self.url = url
        self.startsAt = startsAt
        self.user_flairs = {}

    def to_data(self):
        data = {'id': self.id, 'name': self.name or self.id}
        if self.url:
            data['url'] = self.url
        if self.startsAt:
            data['start'] = f"{self.startsAt:%Y-%m-%d %H:%M}"
        return data


class ChatAnalysis:
    re_kid_years = re.compile(r"(?:\b|\D)({})(?:\b|\D)".format("|".join(
        [f"{y}\\s*(?:г|л|y|j)|{datetime.now().year - y}" for y in range(6, 12)])), re.IGNORECASE)
    re_tourn_id = re.compile(r"^\w{8}$")
    re_chat_id = re.compile(r"^[\w-]{1,64}$")  # ids of studies/broadcasts taken from pasted links
    re_page_json_data = re.compile(r'<script[^>]*\b(?:type="application/json"|id="page-init-data")[^>]*>(.*?)</script>', re.S)

    def __init__(self):
        self.tournaments = {}
        self.tournament_messages = {}
        self.all_messages = {}
        #self.user_messages = defaultdict(dict)
        self.last_refresh: datetime = None
        self.last_tournaments_update: datetime = None
        self.last_teams_update: datetime = None
        self.next_calendar_update: datetime = None
        self.calendar_arenas = []
        self.errors = []
        self.warnings = []
        self.i_update_frequency = 1  # len(API_CHAT_REFRESH_PERIOD) - 1
        self.reset_multi_messages = set()
        self.update_count = 0
        self.tournament_groups = {"monitored": True, "started": True, "created": True, "finished": True}
        self.msg_lock = Lock()
        self.tournaments_lock = Lock()
        self.reports_lock = Lock()
        self.multi_messages = {}
        self.to_timeout = {}
        self.recommended_timeouts = {}
        self.state_tournaments = 0
        self.state_reports = 0
        self.state_users = 0
        self.cache_tournaments = {'state_tournaments': 0}
        self.cache_reports = {'state_reports': 0}
        # Mod data
        self.users: DefaultDict[str, Dict[UserData]] = defaultdict(dict)
        self.selected_msg_id: DefaultDict[str, int] = defaultdict(int)
        self.state_selected_msg: DefaultDict[str, int] = defaultdict(int)
        self.cache_selected_data: DefaultDict[str, tuple] = defaultdict(lambda: (None, None))  # (state, data)
        self.selected_user_num_recent_timeouts: DefaultDict[str, int] = defaultdict(int)
        self.selected_user_num_recent_comm_warnings: DefaultDict[str, int] = defaultdict(int)
        self.selected_user_lock: DefaultDict[str, Lock] = defaultdict(Lock)  # = Lock()

    def add_error(self, text, is_critical=True, verbose=1):
        if is_critical:
            self.errors.append(text)
        else:
            self.warnings.append(text)
        log(text, to_print=True, to_save=True, verbose=verbose)

    def wait_refresh_chats(self):
        now = datetime.now()
        if self.last_refresh:
            wait_s = API_CHAT_REFRESH_PERIOD[self.i_update_frequency] - delta_s(now, self.last_refresh)
            if wait_s > 0:
                time.sleep(wait_s)
        self.last_refresh = now

    def wait_refresh_tournaments(self):
        if self.i_update_frequency == IDX_NO_PAGE_UPDATE:
            time.sleep(1)
            return False
        now_utc = datetime.now(tz=tz.tzutc())
        if not self.last_tournaments_update:
            return True
        return delta_s(now_utc, self.last_tournaments_update) >= PERIOD_UPDATE_TOURNAMENTS

    def update_tournaments(self, non_mod):
        if self.errors:
            return
        now_utc = datetime.now(tz=tz.tzutc())
        self.last_tournaments_update = now_utc
        try:
            if self.tournament_groups["monitored"] or self.tournament_groups["started"] \
                    or self.tournament_groups["created"]:
                active_tournaments = {t.id: t for t in self.get_current_tournaments(non_mod)}
                for tourn_id in list(self.tournaments.keys()):
                    if tourn_id in active_tournaments:
                        self.tournaments[tourn_id].update(active_tournaments[tourn_id])
                        del active_tournaments[tourn_id]
                    elif (not self.tournaments[tourn_id].is_monitored
                          and not self.tournaments[tourn_id].is_active(now_utc)) \
                            or not self.tournaments[tourn_id].is_enabled:
                        with self.msg_lock:
                            try:
                                for del_msg in self.tournaments[tourn_id].messages:
                                    del self.tournament_messages[del_msg.id]
                                    del self.all_messages[del_msg.id]
                            except Exception as exception:
                                log_exception(exception)
                        del self.tournaments[tourn_id]
                for tourn_id, tourn in active_tournaments.items():
                    self.tournaments[tourn_id] = tourn
            self.state_tournaments += 1
            self.get_tournaments()
        except Exception as exception:
            log_exception(exception)
            if not self.tournaments:
                self.add_error(f"ERROR at {now_utc:%Y-%m-%d %H:%M} UTC: {exception}")  # only if it doesn't work from the very beginning
        except:
            self.add_error("ERROR at {now_utc:%Y-%m-%d %H:%M} UTC in update_tournaments")

    def update_chats(self, room_mod, auto_mod=None):
        if self.errors or self.i_update_frequency == IDX_NO_PAGE_UPDATE:
            return
        now_utc = datetime.now(tz=tz.tzutc())
        try:
            for tourn_id in list(self.tournaments.keys()):
                tourn = self.tournaments[tourn_id]
                if tourn.t_type == TournType.Swiss and not CHAT_UPDATE_SWISS:
                    continue
                if not tourn.is_just_added:
                    if not tourn.is_enabled:
                        continue
                    is_ongoing = tourn.is_ongoing(now_utc)
                    if self.update_count == 0 and not is_ongoing:
                        continue
                    if not is_ongoing and tourn.is_distant(now_utc):
                        if not tourn.is_distant_check_due(now_utc):
                            continue
                    elif not is_ongoing:
                        hash_num = sum(ord(ch) for ch in tourn_id)
                        update_period = tourn.update_period(now_utc)
                        if self.update_count % update_period != hash_num % update_period:
                            continue
                self.update_chat(tourn_id, room_mod, auto_mod, now_utc)
                if tourn.is_distant(now_utc):
                    tourn.schedule_distant_check(now_utc)
        except Exception as exception:
            log_exception(exception)
            self.add_error(f"ERROR at {now_utc:%Y-%m-%d %H:%M} UTC: {exception}", True, 2)
        except:
            self.add_error("ERROR at {now_utc:%Y-%m-%d %H:%M} UTC in chat.run")
        self.update_count += 1
        self.state_reports += 1
        self.prepare_reports()
        self.get_tournaments()

    def update_chat(self, tourn_id, room_mod, auto_mod=None, now_utc=None):
        if now_utc is None:
            now_utc = datetime.now(tz=tz.tzutc())
        tourn = self.tournaments[tourn_id]
        if tourn.is_just_added:
            tourn.is_just_added = False
        new_messages, deleted_messages = tourn.download(self.msg_lock, now_utc, room_mod)
        with self.msg_lock:
            if not new_messages and tourn.is_error_404_too_long(now_utc) and not tourn.has_sus_messages():
                del self.tournaments[tourn_id]
                return
            self.sync_messages(tourn_id, new_messages, deleted_messages)
            to_timeout_i = tourn.analyse()
            for m in to_timeout_i.values():
                add_timeout_msg(self.to_timeout, m)
            # Process multiline messages and do timeouts
            multi_msgs, to_timeout_i = tourn.process_frequent_data(now_utc, self.reset_multi_messages)
            self.multi_messages.update(multi_msgs)
            for m in to_timeout_i.values():
                add_timeout_msg(self.to_timeout, m)
            for msg in self.to_timeout.values():
                self.api_timeout(msg, msg.best_ban_reason(), False, auto_mod, is_auto=DO_AUTO_TIMEOUTS)
            self.to_timeout.clear()
            tourn.set_reports(now_utc)

    def sync_messages(self, tourn_id, new_messages, deleted_messages):
            self.tournament_messages.update({msg.id: tourn_id for msg in new_messages})
            self.all_messages.update({msg.id: msg for msg in new_messages})
            for del_msg in deleted_messages:
                del self.tournament_messages[del_msg.id]
                del self.all_messages[del_msg.id]

    def set_msg_ok(self, msg_id):
        try:
            msg = self.all_messages.get(int(msg_id[1:]))
            if msg is not None:
                msg.is_reset = True
                if LOG_RESET_MSGS and msg.score > 20:
                    reason_tag = Reason.to_tag(msg.best_reason())
                    chan = "tournament" if msg.tournament.t_type == TournType.Arena \
                        else "swiss" if msg.tournament.t_type == TournType.Swiss \
                        else "study" if msg.tournament.t_type == TournType.Study \
                        else None
                    log(f"[reset] {reason_tag.upper()} @{msg.username} score={msg.score} "
                        f"{chan.upper()}={msg.tournament.id}: {msg.text}")
                now_utc = datetime.now(tz=tz.tzutc())
                with self.msg_lock:
                    msg.tournament.update_reports(now_utc, self.reset_multi_messages)
                self.state_reports += 1
        except Exception as exception:
            log_exception(exception)
            now_utc = datetime.now(tz=tz.tzutc())
            self.add_error(f"ERROR at {now_utc:%Y-%m-%d %H:%M} UTC: {exception}", False, 2)
            self.state_reports += 1

    def set_multi_msg_ok(self, msg_id):
        try:
            msg_id = int(msg_id[1:])
            self.reset_multi_messages.add(msg_id)
            if msg_id in self.multi_messages:
                now_utc = datetime.now(tz=tz.tzutc())
                with self.msg_lock:
                    self.multi_messages[msg_id][0].tournament.update_reports(now_utc, self.reset_multi_messages)
                del self.multi_messages[msg_id]
        except Exception as exception:
            log_exception(exception)
            now_utc = datetime.now(tz=tz.tzutc())
            self.add_error(f"ERROR at {now_utc:%Y-%m-%d %H:%M} UTC: {exception}", False, 2)
            self.state_reports += 1

    def is_user_up_to_date(self, name, mod):
        username = self.get_selected_username(mod)
        if not username:
            return True
        if name != username:
            return True
        user = self.users[mod.id].get(name)
        if not user:
            return True
        # Assuming that actions are sorted
        last_action_time = user.actions[0].date if user.actions else None
        self.update_selected_user(mod)
        updated_user = self.users[mod.id].get(name)
        if not updated_user:
            return True
        if not updated_user.actions:
            return True
        is_up_to_date = (last_action_time is not None) and (updated_user.actions[0].date <= last_action_time)
        if not is_up_to_date:
            self.add_error(f"WARNING at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: Failed to apply your action"
                           f" to @{name}. There are new entries in the mod log. Please check them first,"
                           f" then you can re-apply your action.", False, 2)
            self.state_reports += 1
        return is_up_to_date

    @staticmethod
    def is_same_msg_timed_out(msg, actions, now_utc):
        for action in actions:
            if not action.is_new(now_utc):
                return False
            if action.is_timeout():
                i = action.details.find(": ")
                if i > 0:
                    text = action.details[i + 2:]
                    if text == msg.text:
                        return True
        return False

    @staticmethod
    def is_modlog_ok_for_timeout(msg, mod, check_perms=False):
        now_utc = datetime.now(tz=tz.tzutc())
        mod_log_data = load_mod_log(msg.username, mod) if mod.is_mod() else load_timeout_log(msg.username, mod)
        if mod_log_data is None:
            mod.last_mod_log_error = now_utc
            return True
        mod_log, actions = get_mod_log(mod_log_data, mod, ModActionType.Chat)
        if check_perms:
            if any([a.is_perms() for a in actions]):
                return False
        return not ChatAnalysis.is_same_msg_timed_out(msg, actions, now_utc)

    def api_timeout(self, msg, reason, is_timeout_manual, mod, is_auto=False):
        reason_tag = Reason.to_tag(reason)
        if reason_tag is None:
            self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: timeout: Unknown reason", False)
            return
        if msg.is_official:
            self.add_error(f"WARNING at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: official account timeout", False)
            return
        if msg.tournament.id not in self.tournaments:
            self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: timeout: "
                           f"Tournament {msg.tournament.id} deleted", False, 2)
            return
        if msg.is_timed_out or msg.is_disabled:
            self.add_error(f"WARNING at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: timeout: "
                           f"Someone else just timed out @{msg.username}'s message", False, 2)
            return
        if msg.is_removed:
            self.add_error(f"WARNING at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: timeout: "
                           f"@{msg.username}'s message is already hidden (SB'ed)", False, 2)
            return
        if mod and not self.is_user_up_to_date(msg.username, mod):
            return
        chan = "tournament" if msg.tournament.t_type == TournType.Arena \
            else "swiss" if msg.tournament.t_type == TournType.Swiss \
            else "study" if msg.tournament.t_type == TournType.Study \
            else None
        text = f'{msg.text[:MAX_LEN_TEXT-1]}…' if len(msg.text) > MAX_LEN_TEXT else msg.text
        data = {'reason': reason_tag,
                'userId': msg.username.lower(),
                'roomId': msg.tournament.id,
                'chan': chan,
                'text': text}
        to_timeout = is_timeout_manual or (is_auto and mod and mod.is_mod())
        if to_timeout:
            if is_auto:
                to_timeout = ChatAnalysis.is_modlog_ok_for_timeout(msg, mod, True)
            elif is_timeout_manual:
                username = self.get_selected_username(mod)
                if username == msg.username:
                    user = self.users[mod.id].get(username)
                    if user:
                        now_utc = datetime.now(tz=tz.tzutc())
                        is_msg = ChatAnalysis.is_same_msg_timed_out(msg, user.actions, now_utc)
                        if is_msg:
                            self.add_error(f"WARNING at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: timeout: "
                                           f"@{msg.username}'s identical message is already timed out", False, 2)
                            return
        if to_timeout:
            url = "https://lichess.org/mod/public-chat/timeout"
            r = mod.api.post(ApiType.ModPublicChatTimeout, url, token=mod.token if mod else '', json=data)
            timeout_tag = ('' if is_timeout_manual else '[AUTO] ') if is_auto else ""
            if len(msg.text) > MAX_LEN_TEXT:
                text = f'{text}{msg.text[MAX_LEN_TEXT-1:]}'
            if 200 <= r.status_code <= 299:
                log(f"{timeout_tag}{reason_tag.upper()} @{msg.username} score={msg.score} "
                    f"{chan.upper()}={msg.tournament.id}: {text}", True, True, 2)
                start_time = msg.time - timedelta(minutes=TIMEOUT_RANGE[0])
                end_time = msg.time + timedelta(minutes=TIMEOUT_RANGE[1])
                for m in self.all_messages.values():
                    if m.username == msg.username and start_time < m.time < end_time:
                        m.set_timed_out()
                        m.is_reset = False
                for m in msg.tournament.messages:
                    if m.username == msg.username:
                        m.set_timed_out()
                        m.is_reset = False
                self.update_selected_user(mod)
                self.recommended_timeouts.pop(msg.id, None)
            else:
                status_info = "invalid token?" if r.status_code == 200 else f"status: {r.status_code}"
                self.add_error(f"ERROR: Timeout ({status_info}):\n{timeout_tag}{reason_tag.upper()} "
                               f"Score: {msg.score} User: {msg.username} "
                               f"RoomId: {msg.tournament.id} Channel: {chan} Text: {text}", False, 2)
        else:
            if msg.id not in self.recommended_timeouts:
                now = datetime.now()
                max_time = timedelta(minutes=int(1.5 * CHAT_TOURNAMENT_FINISHED_AGO))
                self.recommended_timeouts[msg.id] = now
                for msg_id in list(self.recommended_timeouts.keys()):
                    if (not Message.is_id_multi(msg_id) and msg_id not in self.all_messages.keys()) \
                            or (now - max_time > self.recommended_timeouts[msg_id]):
                        self.recommended_timeouts.pop(msg_id, None)

    def timeout(self, msg_id, reason, mod):
        try:
            with self.msg_lock:
                msg = self.all_messages.get(int(msg_id[1:]))
                if msg is not None:
                    reason = int(reason)
                    if reason == 0:
                        reason = msg.best_reason()
                    self.api_timeout(msg, reason, True, mod)
                    now_utc = datetime.now(tz=tz.tzutc())
                    msg.tournament.update_reports(now_utc, self.reset_multi_messages)
                    self.state_reports += 1
        except Exception as exception:
            log_exception(exception)
            self.add_error(f"ERROR at{datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: timeout: {exception}", False)
            self.state_reports += 1

    def timeout_multi(self, mmsg_id, reason, mod, excluded_ids=()):
        try:
            with self.msg_lock:
                msg_id = int(mmsg_id[1:])
                msgs = self.multi_messages.get(msg_id)
                if msgs is not None:
                    reason = int(reason)
                    if reason == 0:
                        reason = Reason.Spam #msgs[0].best_reason()
                    texts = [m.text for m in msgs if not m.is_reset and m.id not in excluded_ids]
                    if not texts:
                        return
                    combined_text = f'[multiline] {" | ".join(texts)}'
                    combined_msg = Message({'u': msgs[0].username, 't': combined_text}, msgs[0].tournament, msgs[0].time)
                    combined_msg.evaluate(self.tournaments[self.tournament_messages[msg_id]].re_usernames)
                    self.api_timeout(combined_msg, reason, True, mod)
                    now_utc = datetime.now(tz=tz.tzutc())
                    tournament = self.tournaments[self.tournament_messages[msg_id]]
                    tournament.update_reports(now_utc, self.reset_multi_messages)
                    self.state_reports += 1
        except Exception as exception:
            log_exception(exception)
            self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: timeout_multi: {exception}", False)
            self.state_reports += 1

    def api_warn(self, username, subject, mod, check_updates=True):
        if subject not in ModAction.warnings.values():
            self.add_error(f"ERROR: Warn: @{username}: Subject: {subject}", False)
            self.state_reports += 1
            return
        if check_updates and not self.is_user_up_to_date(username, mod):
            return
        url = f"https://lichess.org/mod/{username}/warn?subject={subject}"
        r = mod.api.post(ApiType.ModWarn, url, token=mod.token)
        if r.status_code == 200:
            log(f"WARNING @{username}: {subject}", True, True, 2)
            self.update_selected_user(mod)
        else:
            self.add_error(f"ERROR: Warn (status: {r.status_code}):\n@{username}: Subject: {subject}", False)
        self.state_reports += 1

    def api_kidMode(self, username, mod, to_update):
        if not self.is_user_up_to_date(username, mod):
            return False
        url = f"https://lichess.org/mod/{username}/kid?v=true"
        r = mod.api.post(ApiType.ModKid, url, token=mod.token)
        if r.status_code == 200:
            log(f"ACTION @{username}: kidMode", True, True, 2)
            if to_update:
                self.update_selected_user(mod)
                self.state_reports += 1
            return True
        else:
            self.add_error(f"ERROR: action (status: {r.status_code}):\n@{username}: kidMode", False)
            self.state_reports += 1
        return False

    def api_SB(self, username, mod):
        if not self.is_user_up_to_date(username, mod):
            return
        url = f"https://lichess.org/mod/{username}/troll/true"
        r = mod.api.post(ApiType.ModTroll, url, token=mod.token)
        if r.status_code == 200:
            log(f"SB @{username}", True, True, 2)
            self.update_selected_user(mod)
        else:
            self.add_error(f"ERROR: SB (status: {r.status_code}):\n@{username}", False)
        self.state_reports += 1

    def warn(self, username, subject_tag, mod):
        try:
            if subject_tag == "SB":
                self.api_SB(username, mod)
            else:
                to_add_note = False
                if subject_tag.endswith('_Note'):
                    to_add_note = True
                    subject_tag = subject_tag[:-5]
                warning = ModAction.warnings.get(subject_tag)
                if warning:
                    if subject_tag == "kidMode":
                        if to_add_note:
                            user = self.users[mod.id].get(username)
                            if user:
                                bio = html.unescape(user.profile.bio)
                                if bio:
                                    self.send_note(f'Bio: {bio}', username, mod)
                        # TODO: check if kidMode is set already (after?)
                        self.api_kidMode(username, mod, True)
                    elif subject_tag in ModAction.warnings:
                        self.api_warn(username, warning, mod)
                    else:
                        log(f"WRONG WARNING @{username}: {warning}", to_print=True, to_save=True)
                else:
                    self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: warn @{username}: "
                                   f"INCORRECT WARNING: {subject_tag}", False)
                    self.state_reports += 1
        except Exception as exception:
            log_exception(exception)
            self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: warn @{username}: "
                           f"{exception}", False)
            self.state_reports += 1

    def custom_timeout(self, msg_ids, reason, mod):
        try:
            with self.msg_lock:
                if msg_ids:
                    username = None
                    msgs = []
                    for msg_id in msg_ids:
                        msg_id = int(msg_id[1:])
                        msg = self.all_messages.get(msg_id)
                        if username is None:
                            username = msg.username
                        elif username != msg.username:
                            raise Exception(f"Messages of different users: {username} != {msg.username}")
                        msgs.append(msg)
                    reason = int(reason)
                    if reason == 0:
                        reason = Reason.Spam  # msg.best_reason()
                    now_utc = datetime.now(tz=tz.tzutc())
                    if len(msgs) > 1:
                        combined_text = f'[multiline] {" | ".join([m.text for m in msgs])}'
                        combined_msg = Message({'u': msgs[0].username, 't': combined_text}, msgs[0].tournament, msgs[0].time)
                        first_msg_id = int(msg_ids[0][1:])
                        combined_msg.evaluate(self.tournaments[self.tournament_messages[first_msg_id]].re_usernames)
                        self.api_timeout(combined_msg, reason, True, mod)
                    else:
                        self.api_timeout(msgs[0], reason, True, mod)
                    msgs[0].tournament.update_reports(now_utc, self.reset_multi_messages)
                    self.state_reports += 1
        except Exception as exception:
            log_exception(exception)
            self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: custom_timeout: {exception}", False)
            self.state_reports += 1

    def set_update(self, i_update_frequency):
        if i_update_frequency is None:
            return
        try:
            self.i_update_frequency = max(0, min(len(API_CHAT_REFRESH_PERIOD), int(i_update_frequency)))
        except:
            return

    def get_selected_username(self, mod):
        if not self.selected_msg_id[mod.id]:
            return None
        msg = self.all_messages.get(self.selected_msg_id[mod.id])
        if not msg:
            return None
        return msg.username

    def update_selected_user(self, mod):
        try:
            username = self.get_selected_username(mod)
            if not username:
                return
            user = UserData(username, mod)
            now_utc = datetime.now(tz=tz.tzutc())
            if mod.is_timeout and (mod.last_mod_log_error is None
                                   or now_utc > mod.last_mod_log_error + timedelta(minutes=DELAY_ERROR_READ_MOD_LOG)):
                with self.selected_user_lock[mod.id]:
                    self.selected_user_num_recent_timeouts[mod.id] = 0
                    self.selected_user_num_recent_comm_warnings[mod.id] = 0
                    mod_log_data = load_mod_log(username, mod) if mod.is_mod() else load_timeout_log(username, mod)
                    if mod_log_data is None:
                        mod.last_mod_log_error = now_utc
                    else:
                        user.mod_log, user.actions = get_mod_log(mod_log_data, mod, ModActionType.Chat)
                        time_last_SB = None
                        for action in user.actions:
                            dt = action.get_datetime()
                            if action.is_SB() and (time_last_SB is None or dt > time_last_SB):
                                time_last_SB = dt
                        time_last_comm_warning = None
                        for action in user.actions:
                            if action.is_comm_warning() and not action.is_old(now_utc):
                                dt = action.get_datetime()
                                if time_last_SB is None or dt > time_last_SB:
                                    self.selected_user_num_recent_comm_warnings[mod.id] += 1
                                    if time_last_comm_warning is None or dt > time_last_comm_warning:
                                        time_last_comm_warning = dt
                        for action in user.actions:
                            if action.is_timeout() and not action.is_old(now_utc):
                                dt = action.get_datetime()
                                if (time_last_comm_warning is None or dt > time_last_comm_warning) and \
                                   (time_last_SB is None or dt > time_last_SB):
                                    self.selected_user_num_recent_timeouts[mod.id] += 1
                        mod.last_mod_log_error = None
            else:
                mod_log_data = None
            if mod.to_read_notes and (mod.last_notes_error is None
                                      or now_utc > mod.last_notes_error + timedelta(minutes=DELAY_ERROR_READ_MOD_LOG)):
                user.notes = get_notes(username, mod, mod_log_data)
                if user.notes is None:
                    mod.last_notes_error = now_utc
                    user.notes = ""
                else:
                    mod.last_notes_error = None
            for un in list(self.users[mod.id].keys()):
                if delta_s(now_utc, self.users[mod.id][un].time_update) > LIFETIME_USER_CACHE:
                    del self.users[mod.id][un]
            self.users[mod.id][username] = user
        except Exception as exception:
            log_exception(exception)

    def refresh_selected(self, mod, room_mod, auto_mod):
        now_utc = datetime.now(tz=tz.tzutc())
        msg_id = self.selected_msg_id[mod.id]
        if msg_id:
            tourn_id = self.tournament_messages.get(msg_id)
            if tourn_id:
                self.update_chat(tourn_id, room_mod, auto_mod, now_utc)
                self.state_reports += 1
                #self.get_tournaments()  # -- uncomment out to update #messages in the tounaments list
        # Uncomment out to update only the selected tournament:
        #msg_id = f"C{msg_id}" if self.selected_msg_id[mod.id] else "--"
        #self.select_message(msg_id, mod, update_selected_user=False)

    def select_message(self, msg_id, mod, update_selected_user=True):
        self.state_selected_msg[mod.id] += 1
        try:
            self.selected_msg_id[mod.id] = 0 if msg_id == "--" else int(msg_id[1:])
        except ValueError:
            self.selected_msg_id[mod.id] = 0
        if update_selected_user and self.selected_msg_id[mod.id]:
            self.update_selected_user(mod)

    def get_selected_state(self, mod):
        return self.state_reports + self.state_users + self.state_selected_msg[mod.id]

    def get_messages_nearby(self, msg_id, mod):
        def get_warn_btn(subject_tag, btn_title, is_highlighted, is_disabled=False, txt_class=""):
            return {'subject': subject_tag, 'title': btn_title, 'bold': bool(is_highlighted), 'disabled': bool(is_disabled),
                    'cls': txt_class}

        def is_recent(times, key, time_now):
            return (times[key] is not None) and (delta_s(time_now, times[key]) <= RECENT_WARNING)

        def add_comm_info(user_data, user_msgs):
            """Recent warnings/timeouts of the user and the items of the Action menu (rendered by the page)."""
            with self.selected_user_lock[mod.id]:
                comm = {'warnings': self.selected_user_num_recent_comm_warnings[mod.id],
                        'timeouts': self.selected_user_num_recent_timeouts[mod.id], 'kid': False, 'menu': None}
            if mod.is_mod() and user_msgs and not user_msgs[-1].is_official:
                user_name = user_data.name
                is_timed_out = False
                is_banable = False
                reasons = [0] * Reason.Size
                for user_msg in user_msgs:
                    if user_msg.is_timed_out:
                        is_timed_out = True
                        i_reason = user_msg.best_reason()
                        if i_reason:
                            reasons[i_reason] += 1
                            is_banable = user_msg.is_banable()
                last_time = {'SB': None, 'timeout': None, 'spam': None, 'insult': None, 'trolling': None,
                             'shaming': None, 'ad': None, 'team_ad': None}
                last_timeout_reason = Reason.No
                is_SBed = False  # workaround as I have no idea how to get this flag any other way
                is_kid = False  # same here
                was_kid = False
                for action in user_data.actions:
                    dt = action.get_datetime()
                    if (action.action == 'troll' or action.action == 'untroll') \
                            and (last_time['SB'] is None or dt > last_time['SB']):
                        last_time['SB'] = dt
                        is_SBed = action.is_SB()
                    elif action.is_timeout():
                        if last_time['timeout'] is None or dt > last_time['timeout']:
                            last_time['timeout'] = dt
                            last_timeout_reason = action.get_timeout_reason()
                    elif action.is_kidMode():
                        was_kid = True
                        if user_msgs[-1].delay is None or dt >= user_msgs[-1].time - timedelta(seconds=user_msgs[-1].delay):
                            is_kid = True
                    elif action.action == 'modMessage':
                        if action.is_spam() and (last_time['spam'] is None or dt > last_time['spam']):
                            last_time['spam'] = dt
                        elif action.is_insult() and (last_time['insult'] is None or dt > last_time['insult']):
                            last_time['insult'] = dt
                        elif action.is_trolling() and (last_time['trolling'] is None or dt > last_time['trolling']):
                            last_time['trolling'] = dt
                        elif action.is_shaming() and (last_time['shaming'] is None or dt > last_time['shaming']):
                            last_time['shaming'] = dt
                        elif action.is_ad() and (last_time['ad'] is None or dt > last_time['ad']):
                            last_time['ad'] = dt
                        elif action.is_team_ad() and (last_time['team_ad'] is None or dt > last_time['team_ad']):
                            last_time['team_ad'] = dt
                now_utc = datetime.now(tz=tz.tzutc())
                is_recent_timeout = last_time['timeout'] and delta_s(now_utc, last_time['timeout']) <= RECENT_TIMEOUT
                if last_timeout_reason != Reason.No and is_recent_timeout:
                    reasons[last_timeout_reason] += 1
                buttons = []
                if is_timed_out or is_recent_timeout:
                    buttons.append(get_warn_btn('shaming', "Warn: Accusations", reasons[Reason.Shaming],
                                                is_disabled=is_recent(last_time, 'shaming', now_utc)))
                    buttons.append(get_warn_btn('insult', "Warn: Insult", reasons[Reason.Offensive],
                                                is_disabled=is_recent(last_time, 'insult', now_utc)))
                    buttons.append(get_warn_btn('spam', "Warn: Spam", reasons[Reason.Spam],
                                                is_disabled=is_recent(last_time, 'spam', now_utc)))
                    buttons.append(get_warn_btn('trolling', "Warn: Trolling", reasons[Reason.Other],
                                                is_disabled=is_recent(last_time, 'trolling', now_utc)))
                    buttons.append(get_warn_btn('ad', "Warn: Ads", False,
                                                is_disabled=is_recent(last_time, 'ad', now_utc)))
                    buttons.append(get_warn_btn('team_ad', "Warn: Team Ad", False,
                                                is_disabled=is_recent(last_time, 'team_ad', now_utc)))
                    buttons.append(None)  # divider
                    is_SBable = user_data.notes and (is_banable or self.selected_user_num_recent_comm_warnings[mod.id]
                                                     or self.selected_user_num_recent_timeouts[mod.id])
                    buttons.append(get_warn_btn('SB', "Shadowban", True, txt_class="text-danger",
                                                is_disabled=is_SBed or not is_SBable))
                kid_sus = ChatAnalysis.re_kid_years.search(user_data.profile.bio)
                if kid_sus:
                    comm['kid'] = True
                    if not is_kid and not is_SBed:
                        user_data.bio_add = f'<button class="btn btn-danger text-nowrap align-baseline flex-grow-0 py-0 ' \
                                            f'px-1 ms-1" data-user="{html.escape(user_name)}" ' \
                                            f'onclick="warn(this, this.dataset.user, \'kidMode_Note\');">Kid+Note</button>'
                if buttons or (not is_kid and not is_SBed):
                    buttons.append(get_warn_btn('kidMode', "Kid Mode", kid_sus, txt_class="text-warning",
                                                is_disabled=is_kid))
                if buttons:
                    comm['menu'] = {'cls': "btn-warning" if not was_kid and (kid_sus or len(buttons) > 1) else "btn-secondary",
                                    'items': buttons}
            return comm

        state = self.get_selected_state(mod)

        def create_output(selected, user_data=None, user_msgs=None):
            data = {'selected': selected}
            if user_data:
                comm = add_comm_info(user_data, user_msgs)  # before get_profile(): may add the Kid+Note button
                data.update({'selected-user': user_data.name, 'user-profile': user_data.get_profile(),
                             'user-info': user_data.get_user_info(CHAT_CREATED_DAYS_AGO, CHAT_NUM_PLAYED_GAMES),
                             'user-comm': comm, 'mod-notes': user_data.notes, 'mod-log': user_data.mod_log})
            else:
                data.update({'selected-user': "", 'mod-notes': "", 'mod-log': "", 'user-info': "", 'user-profile': "",
                             'user-comm': None})
            # Fingerprint of the content: the page gets the data again only when it has changed
            content = json.dumps(data, sort_keys=True, default=str).encode()
            data['selected_version'] = hashlib.sha1(content).hexdigest()[:16]
            self.cache_selected_data[mod.id] = (state, data)
            return data

        selected = None
        try:
            tourn_id = self.tournament_messages.get(msg_id)
            tournament = self.tournaments.get(tourn_id)
            if tournament:
                selected = {'tourn': tournament.get_header(short=False),
                            'update': f'{tournament.last_update:%H:%M:%S} UTC' if tournament.last_update else ""}
            if not msg_id:
                return create_output(selected)
            with self.msg_lock:
                messages = tournament.messages if tournament else []
                msg_i = next((msg for msg in messages if msg.id == msg_id), None)
                if msg_i is None:
                    selected = selected or {}
                    selected['warning'] = "Warning: Message has been removed"
                    return create_output(selected)
                username = msg_i.username
                u = self.users[mod.id].get(username)
                if not u or not u.is_up_to_date():
                    self.update_selected_user(mod)
                user = self.users[mod.id].get(username)
                selected.update({'id': msg_id, 'diff': any([a.is_perms() for a in user.actions]),
                                 'more': tournament.is_more(), 'msgs': [msg.to_data() for msg in messages]})
                user_msgs = [msg for msg in messages if msg.username == username]
            return create_output(selected, user, user_msgs)
        except Exception as exception:
            log_exception(exception)
            selected = selected or {}
            selected['error'] = f"Error: {exception}"
            return create_output(selected)

    def update_selected_data(self, mod):
        if self.get_selected_state(mod) != self.cache_selected_data[mod.id][0]:
            self.get_messages_nearby(self.selected_msg_id[mod.id], mod)

    def clear_errors(self, tourn_id):
        try:
            if tourn_id == "global":
                self.errors.clear()
                self.warnings.clear()
            else:
                tournament = self.tournaments.get(tourn_id)
                if tournament:
                    tournament.clear_errors()
                    now_utc = datetime.now(tz=tz.tzutc())
                    tournament.update_reports(now_utc, self.reset_multi_messages)
                else:
                    self.add_error(f"ERROR: Failed to clear tournament errors: \"{tourn_id}\"", False)
        except Exception as exception:
            log_exception(exception)
            self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: clear_errors({tourn_id}): "
                           f"{exception}", False)
        self.state_reports += 1

    def set_tournament(self, tourn_id, checked):
        tournament = self.tournaments.get(tourn_id)
        if not tournament:
            self.add_error(f"WARNING: No tournament \"{tourn_id}\" to set {checked}", False)
            self.state_reports += 1
            return
        is_enabled = (not tournament.is_enabled) if checked is None else checked
        tournament.set_enabled(is_enabled, self)

    def delete_tournament(self, tourn_id):
        tournament = self.tournaments.get(tourn_id)
        if tournament:
            tournament.is_monitored = False
            tournament.is_frequent = False
            self.state_tournaments += 1
        else:
            self.add_error(f"WARNING: No tournament \"{tourn_id}\" to delete", False)
            self.state_reports += 1
        return self.get_tournaments()

    def set_frequent(self, tourn_id, is_frequent):
        """Checks an added tournament's chat as often as possible instead of on the normal schedule."""
        tournament = self.tournaments.get(tourn_id)
        if tournament and tournament.is_monitored:
            tournament.is_frequent = is_frequent
            self.state_tournaments += 1
        else:
            self.add_error(f"WARNING: No added tournament \"{tourn_id}\"", False)
            self.state_reports += 1
        return self.get_tournaments()

    def set_tournament_group(self, group, checked):
        now_utc = datetime.now(tz=tz.tzutc())
        active_tournaments = self.get_time_sorted_tournaments(now_utc, active_only=False)
        if group in self.tournament_groups and group != "monitored":
            if checked is None:
                checked = not self.tournament_groups[group]
            self.tournament_groups[group] = checked
            if group == "created":
                for tourney in active_tournaments:
                    if tourney.is_created(now_utc):
                        tourney.set_enabled(checked, self)
            elif group == "started":
                for tourney in active_tournaments:
                    if tourney.is_ongoing(now_utc):
                        tourney.set_enabled(checked or tourney.is_monitored, self)
            elif group == "finished":
                for tourney in active_tournaments:
                    if tourney.is_finished(now_utc):
                        tourney.set_enabled(checked, self)
        self.state_tournaments += 1
        return self.get_tournaments(active_tournaments)

    def add_tournament(self, page, non_mod, room_mod, auto_mod=None):
        str_lichess = "https://lichess.org/"
        if page:
            page = page.strip()
            if page.startswith('/'):
                page = page[1:]
            i1 = page.find("?")
            i2 = page.find('#')
            i = i1 if i2 < 0 else i2 if i1 < 0 else min(i1, i2)
            if i >= 0:
                page = page[:i]
        if len(page) == 8 and ChatAnalysis.re_tourn_id.search(page):
            page = f'{arena_tournament_page}{page}'
        if page and page.startswith(str_lichess):
            i = page.rfind('/')
            if 0 < i < len(page) and ChatAnalysis.re_chat_id.match(page[i + 1:]):
                tourn_id = page[i + 1:]
                if tourn_id in self.tournaments:
                    self.tournaments[tourn_id].is_monitored = True
                else:
                    if page.startswith(arena_tournament_page) and i == len(arena_tournament_page) - 1:
                        url_tournament = f"https://lichess.org/api/tournament/{tourn_id}"
                        r = non_mod.api.get(ApiType.ApiTournamentId, url_tournament, token=None)
                        if r.status_code != 200:
                            raise Exception(f"ERROR /api/tournament/{tourn_id}: Status Code {r.status_code}")
                        arena = r.json()
                        if tourn_id != arena['id']:
                            raise Exception(f"ERROR {page}: Wrong ID {tourn_id} != {arena['id']}")
                        self.tournaments[tourn_id] = Tournament(arena, TournType.Arena, is_monitored=True)
                    elif page.startswith(swiss_tournament_page) and i == len(swiss_tournament_page) - 1:
                        url_swiss = f"https://lichess.org/api/swiss/{tourn_id}"
                        r = non_mod.api.get(ApiType.ApiSwiss, url_swiss, token=None)
                        if r.status_code != 200:
                            raise Exception(f"ERROR /api/swiss/{tourn_id}: Status Code {r.status_code}")
                        swiss = r.json()
                        if tourn_id != swiss['id']:
                            raise Exception(f"ERROR {page}: Wrong ID {tourn_id} != {swiss['id']}")
                        self.tournaments[tourn_id] = Tournament(swiss, TournType.Swiss, is_monitored=True)
                    else:
                        j = page[0:i].rfind('/')
                        name = page[j + 1:i] if j > len(str_lichess) and i > j + 1 else tourn_id
                        data = {'id': tourn_id,
                                'createdBy': "lichess",
                                'nbPlayers': 0,
                                'startsAt': None,
                                'name': name,
                                'status': "started"
                                }
                        self.tournaments[tourn_id] = Tournament(data, TournType.Study, link=page, is_monitored=True)
                self.tournaments[tourn_id].is_just_added = True
                self.update_chat(tourn_id, room_mod, auto_mod)
                self.state_tournaments += 1
                self.state_reports += 1
        return self.get_tournaments()

    def load_more(self, tourn_id, mod):
        tournament = self.tournaments.get(tourn_id)
        if tournament:
            tournament.set_max_messages(True, self)
        else:
            self.add_error(f"WARNING: No tournament \"{tourn_id}\" to load more messages", False)
        self.state_reports += 1
        return self.get_tournaments()

    def get_score_sorted_tournaments(self, now_utc, active_only=True):
        active_tournaments = [tourn for tourn in self.tournaments.values() if not active_only or tourn.is_active(now_utc)]
        active_tournaments.sort(key=lambda tourn: tourn.priority_score(), reverse=True)
        return active_tournaments

    def get_time_sorted_tournaments(self, now_utc, active_only=True):
        active_tournaments = [tourn for tourn in self.tournaments.values() if not active_only or tourn.is_active(now_utc)]
        active_tournaments.sort(key=lambda tourn: tourn.priority_time(now_utc), reverse=True)
        return active_tournaments

    def get_changes(self, mod, reports_state=None, selected_version=None):
        """Returns the parts of the chat data that differ from the versions the page already has:
        the reports (versioned by 'state_reports') and the selected chat with the user info ('selected_version')."""
        self.prepare_reports()
        with self.reports_lock:
            self.update_selected_data(mod)
            data = {}
            if str(self.cache_reports['state_reports']) != str(reports_state):
                data.update(self.cache_reports)
            selected = self.cache_selected_data[mod.id][1]
            if selected and selected['selected_version'] != selected_version:
                data.update(selected)
            return data

    def msgs_query(self, username, text, tournId, date_begin, date_end, num_msgs, mod):
        if not mod.is_mod():
            return None
        order_by = [Messages.time, Messages.id] if date_begin and not date_end else [-Messages.time, -Messages.id]
        date_begin = f"{date_begin}T00:00" if date_begin else "2020-01-01T00:00"
        date_begin = datetime.strptime(date_begin, '%Y-%m-%dT%H:%M')
        where = Messages.time >= date_begin.replace(tzinfo=None)
        if date_end:
            date_end = datetime.strptime(f"{date_end}T23:59", '%Y-%m-%dT%H:%M')
            where &= Messages.time <= date_end
        if username:
            where &= Messages.username.collate('NOCASE') == username
        if text:
            where &= Messages.text.contains(text).collate('NOCASE')
        if tournId:
            where &= Messages.tournament.collate('NOCASE') == tournId
        try:
            limit = int(num_msgs)
        except:
            limit = 100
        rows = list(Messages.select().where(where).order_by(*order_by).limit(limit).execute())
        msgs = [[msg.id, f'{msg.time:%Y-%m-%d %H:%M}', msg.tournament, msg.username, html.escape(msg.text)] for msg in rows]
        return {'msgs': msgs, 'chats': self.get_chat_names({msg.tournament for msg in rows})}

    def get_chat_names(self, chat_ids):
        """Names and links of the chats that are known (in memory or in the chats table), by chat id."""
        names = {}
        for tourn_id in chat_ids:
            tourn = self.tournaments.get(tourn_id)
            if tourn:
                names[tourn_id] = {'n': tourn.name, 'u': tourn.chat_link()}
        unknown = [tourn_id for tourn_id in chat_ids if tourn_id not in names]
        for i in range(0, len(unknown), 500):
            for row in Chats.select().where(Chats.id.in_(unknown[i:i + 500]) & (Chats.type != TournType.Unknown.value)):
                names[row.id] = {'n': row.name, 'u': row.url}
        return names

    def get_chat_info(self, tourn_id, non_mod):
        """Name and link of a chat: of a tournament in memory, from the chats table, or else asked from Lichess and saved."""
        tourn = self.tournaments.get(tourn_id)
        if tourn:
            return ChatInfo(tourn.id, tourn.t_type, tourn.name, tourn.chat_link(), tourn.startsAt)
        now = datetime.now(tz=tz.tzutc()).replace(tzinfo=None)
        row = Chats.get_or_none(Chats.id == tourn_id)
        if row and (row.type != TournType.Unknown.value or now - row.checkedAt < timedelta(days=CHAT_UNKNOWN_RECHECK)):
            return ChatInfo(row.id, TournType(row.type), row.name, row.url, row.startsAt)
        try:
            tourn = ChatAnalysis.lookup_chat(tourn_id, non_mod)
        except Exception as exception:
            log_exception(exception)
            return ChatInfo(tourn_id)
        if tourn:
            tourn.save_chat()
            return ChatInfo(tourn.id, tourn.t_type, tourn.name, tourn.chat_link(), tourn.startsAt)
        if tourn is None:
            Chats.replace(id=tourn_id, type=TournType.Unknown.value, checkedAt=now).execute()
        return ChatInfo(tourn_id)

    @staticmethod
    def lookup_chat(tourn_id, non_mod):
        """Asks Lichess what the chat is: returns a Tournament, None if Lichess doesn't know the id, False on other errors."""
        def broadcast_round(data):
            r = data['round']
            r_data = {'id': r['id'], 'createdBy': "lichess", 'nbPlayers': 0, 'startsAt': r.get('startsAt'),
                      'name': f"{r['name']} | {data['tour']['name']}", 'status': "finished" if r.get('finished') else "unknown"}
            return Tournament(r_data, TournType.Study, r.get('url', f"https://lichess.org/broadcast/-/-/{r['id']}"))

        for api_type, url, create in [
                (ApiType.ApiTournamentId, f"https://lichess.org/api/tournament/{tourn_id}",
                 lambda data: Tournament(data, TournType.Arena)),
                (ApiType.ApiSwiss, f"https://lichess.org/api/swiss/{tourn_id}", lambda data: Tournament(data, TournType.Swiss)),
                (ApiType.ApiBroadcastRound, f"https://lichess.org/api/broadcast/-/-/{tourn_id}", broadcast_round)]:
            r = non_mod.api.get(api_type, url, token=None)
            if r.status_code == 404:
                continue
            if r.status_code != 200:
                return False
            return create(r.json())
        return None

    def get_chat_messages(self, tourn_id, msg_id, direction, non_mod):
        """Stored messages of a chat for /comms: around msg_id (the last ones if there is none),
        or, with direction "before"/"after", the ones before/after msg_id."""
        info = self.get_chat_info(tourn_id, non_mod)
        in_chat = Messages.tournament == tourn_id
        anchor = Messages.get_or_none((Messages.id == msg_id) & in_chat) if msg_id is not None else None

        def earlier(n):
            where = in_chat
            if anchor:
                where &= (Messages.time < anchor.time) | ((Messages.time == anchor.time) & (Messages.id < anchor.id))
            rows = list(Messages.select().where(where).order_by(-Messages.time, -Messages.id).limit(n + 1))
            return rows[:n][::-1], len(rows) > n

        def later(n):
            where = in_chat & ((Messages.time > anchor.time) | ((Messages.time == anchor.time) & (Messages.id > anchor.id)))
            rows = list(Messages.select().where(where).order_by(Messages.time, Messages.id).limit(n + 1))
            return rows[:n], len(rows) > n

        data = {'chat': info.to_data()}
        if direction == "before" and anchor:
            rows, data['more_before'] = earlier(COMMS_CHAT_MORE)
        elif direction == "after" and anchor:
            rows, data['more_after'] = later(COMMS_CHAT_MORE)
        elif direction:
            rows = []
        elif anchor:
            rows_before, data['more_before'] = earlier(COMMS_CHAT_AROUND)
            rows_after, data['more_after'] = later(COMMS_CHAT_AROUND)
            rows = [*rows_before, anchor, *rows_after]
        else:
            rows, data['more_before'] = earlier(2 * COMMS_CHAT_AROUND)
            data['more_after'] = False
        data['msgs'] = self.evaluate_stored_messages(rows, info)
        return data

    def evaluate_stored_messages(self, rows, info):
        """Message data of database rows; messages of a tournament in memory are already evaluated."""
        tourn = self.tournaments.get(info.id)
        with self.msg_lock:
            known = {msg.db_id: msg for msg in tourn.messages if msg.db_id is not None and msg.score is not None} \
                if tourn else {}
            re_usernames = tourn.re_usernames.copy() if tourn else []
        msgs = []
        for row in rows:
            msg = known.get(row.id)
            if msg is None:
                msg = Message({'u': row.username, 't': row.text, 'r': row.removed, 'd': row.disabled}, tourn or info,
                              row.time, row.delay, row.id, row.timeout)
                msg.evaluate(re_usernames)
            msg_data = msg.to_data()
            msg_data['id'] = row.id
            msgs.append(msg_data)
        return msgs

    def prepare_reports(self):
        with self.reports_lock:
            if self.state_reports != self.cache_reports['state_reports']:
                # Main content
                now_utc = datetime.now(tz=tz.tzutc())
                active_tournaments = self.get_score_sorted_tournaments(now_utc)
                reports = [tourn.reports for tourn in active_tournaments if tourn.reports]
                multiline_reports = []
                for tourn in active_tournaments:
                    if tourn.multiline_reports:
                        multiline_reports.extend(tourn.multiline_reports)
                multiline_reports.sort(key=lambda t: t[0], reverse=True)
                self.cache_reports = {'reports': reports, 'multiline-reports': [info for score, info in multiline_reports],
                                      'errors': self.errors + self.warnings, 'time': f"{now_utc:%H:%M} UTC",
                                      'state_reports': self.state_reports}

    def get_tournaments_data(self, state):
        try:
            state = int(state)
        except:
            state = -1
        with self.tournaments_lock:
            if state == self.cache_tournaments['state_tournaments']:
                return {'state_tournaments': state}
            return self.cache_tournaments.copy()

    def get_tournaments(self, active_tournaments=None):
        with self.tournaments_lock:
            if self.state_tournaments + self.state_reports == self.cache_tournaments['state_tournaments']:
                return self.cache_tournaments.copy()

            now_utc = datetime.now(tz=tz.tzutc())
            if active_tournaments is None:
                active_tournaments = self.get_time_sorted_tournaments(now_utc, active_only=False)
            counts = {group: [0, 0] for group in self.tournament_groups}  # [enabled, all]
            items = []
            for tourney in active_tournaments:
                state = tourney.get_state(now_utc)
                groups = [state, "monitored"] if tourney.is_monitored else [state]
                for group in groups:
                    counts[group][1] += 1
                    if tourney.is_enabled:
                        counts[group][0] += 1
                item = tourney.get_list_item(now_utc)
                item['state'] = state
                items.append(item)
            self.cache_tournaments = {
                'groups': {group: {'on': self.tournament_groups[group],
                                   'n': f"{n_all}" if n_enabled == n_all else f"{n_enabled} / {n_all}"}
                           for group, (n_enabled, n_all) in counts.items()},
                'list': items}
            self.cache_tournaments['state_tournaments'] = self.state_tournaments + self.state_reports
            return self.cache_tournaments.copy()

    def send_note(self, note, username, mod):
        """Adds a note to the user; returns True on success."""
        try:
            if not note or not username:
                raise Exception(f"Wrong note: [{username}]: {note}")
            if not add_note(username, note, mod):
                return False
            user = self.users[mod.id].get(username)
            if user and user.is_up_to_date():
                user.notes = get_notes(username, mod)
            else:
                self.update_selected_user(mod)
            self.state_users += 1
            return True
        except Exception as exception:
            log_exception(exception)
            self.add_error(f"ERROR at {datetime.now(tz=tz.tzutc()):%Y-%m-%d %H:%M} UTC: send_note: {exception}", False, 2)
            self.state_reports += 1
        return False

    def clear_messages_database(self):
        old_dt = datetime.now(tz=tz.tzutc()).replace(tzinfo=None) - timedelta(days=CHAT_MSGS_LIFETIME)
        with db.atomic():
            with self.msg_lock:
                Messages.delete().where(Messages.time < old_dt).execute()
                Chats.delete().where(Chats.checkedAt < old_dt).execute()

    def get_calendar_arenas(self, non_mod, now_utc):
        if self.next_calendar_update is None or now_utc >= self.next_calendar_update:
            try:
                url = "https://lichess.org/tournament/calendar"
                r = non_mod.api.get(ApiType.TournamentCalendar, url, token=None)
                if r.status_code != 200:
                    raise Exception(f"ERROR /tournament/calendar: Status Code {r.status_code}")
                arenas = None
                for page_data in ChatAnalysis.re_page_json_data.finditer(r.text):
                    try:
                        arenas = json.loads(page_data.group(1))['data']['tournaments']
                        break
                    except (ValueError, KeyError, TypeError):
                        continue
                if arenas is None:
                    raise Exception("ERROR /tournament/calendar: no tournament data")
                self.calendar_arenas = arenas
                self.next_calendar_update = now_utc + timedelta(seconds=PERIOD_UPDATE_CALENDAR)
            except Exception as exception:
                log_exception(exception)
                self.next_calendar_update = now_utc + timedelta(seconds=PERIOD_RETRY_CALENDAR)
        return self.calendar_arenas

    def get_current_tournaments(self, non_mod):
        now_utc = datetime.now(tz=tz.tzutc())
        do_teams_update = (not self.last_teams_update) or (delta_s(now_utc, self.last_teams_update) >= PERIOD_UPDATE_TEAMS)
        self.last_teams_update = now_utc
        arenas = []
        # Arenas of official teams
        if do_teams_update:
            for teamId in tournament_teams:
                url = f"https://lichess.org/api/team/{teamId}/arena"
                data = non_mod.api.get_ndjson(ApiType.ApiTeamArena, url, non_mod.token)
                arenas.extend(data)
        # Arena
        url = "https://lichess.org/api/tournament"
        r = non_mod.api.get(ApiType.ApiTournament, url, token=None)
        if r.status_code != 200:
            raise Exception(f"ERROR /api/tournament: Status Code {r.status_code}")
        data = r.json()
        arenas.extend([*data['created'], *data['started'], *data['finished']])
        tournaments = []
        arena_ids = set()
        for arena in arenas:
            if arena['id'] not in arena_ids:
                arena_ids.add(arena['id'])
                tourn = Tournament(arena, TournType.Arena)
                if tourn.is_active(now_utc):
                    tournaments.append(tourn)
        # Scheduled arenas, which /api/tournament lists only a few hours before they start
        known_ids = {tourn.id for tourn in tournaments}
        for arena in self.get_calendar_arenas(non_mod, now_utc):
            try:
                if arena['id'] not in known_ids:
                    tourn = Tournament(arena, TournType.Arena, is_calendar=True)
                    if tourn.is_active(now_utc):
                        known_ids.add(tourn.id)
                        tournaments.append(tourn)
            except Exception as exception:
                log_exception(exception)
        # Swiss
        if do_teams_update:
            swiss_ids = set()
            for teamId in tournament_teams:
                url = f"https://lichess.org/api/team/{teamId}/swiss"
                swiss_data = non_mod.api.get_ndjson(ApiType.ApiTeamSwiss, url, non_mod.token, params={'max': 300})
                for swiss in swiss_data:
                    try:
                        if swiss['id'] not in swiss_ids:
                            swiss_ids.add(swiss['id'])
                            tourn = Tournament(swiss, TournType.Swiss)
                            if tourn.is_active(now_utc):
                                tournaments.append(tourn)
                    except Exception as exception:
                        log_exception(exception)
        # Broadcast
        url = f"https://lichess.org/api/broadcast?nb={NUM_RECENT_BROADCASTS_TO_FETCH}"
        broadcast_data = non_mod.api.get_ndjson(ApiType.ApiBroadcast, url, non_mod.token)
        for broadcast in broadcast_data:
            try:
                broadcast_name = broadcast['tour']['name']
                for r in broadcast['rounds']:
                    r['createdBy'] = "lichess"
                    r['nbPlayers'] = 0
                    r['name'] = f"{r['name']} | {broadcast_name}"
                    r['status'] = "finished" if r.get('finished') else "unknown"
                    tourn = Tournament(r, TournType.Study, r.get('url', f"https://lichess.org/broadcast/-/-/{r['id']}"))
                    if tourn.is_active(now_utc):
                        tournaments.append(tourn)
            except Exception as exception:
                log_exception(exception)
        return tournaments
