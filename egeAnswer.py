# -*- coding: utf-8 -*-
"""
Графическая оболочка для egeAnswer.py
Использует tkinter (встроен в Python).
"""
import re
import html
import json
import time
import queue
import threading
import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox, filedialog
from pathlib import Path

import requests
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException
from sdamgia import SdamGIA


# ---------- НАСТРОЙКИ ----------
LOGIN_URL = "https://rus-ege.sdamgia.ru/"
DEFAULT_EMAIL = "почта аккаунта"
DEFAULT_PASSWORD = "пароль"
CONFIG_FILE = Path.home() / ".ege_answer_helper.json"
COOKIES_FILE = Path.home() / ".ege_answer_cookies.json"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
# ------------------------------


# ---------- 1. Selenium: вход ----------
def create_incognito_driver(headless=False):
    options = webdriver.ChromeOptions()
    options.add_argument("--incognito")
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-infobars")
    if headless:
        options.add_argument("--headless=new")
    return webdriver.Chrome(options=options)


def login_sdamgia(driver, email, password, log) -> bool:
    driver.get(LOGIN_URL)
    try:
        email_field = WebDriverWait(driver, 10).until(
            EC.presence_of_element_located((
                By.CSS_SELECTOR,
                "input[type='email'], input[name='email'], "
                "input[id='email'], input[placeholder*='почт' i]"
            ))
        )
        email_field.clear()
        email_field.send_keys(email)

        password_field = driver.find_element(
            By.CSS_SELECTOR,
            "input[type='password'], input[name='password'], input[id='password']"
        )
        password_field.clear()
        password_field.send_keys(password)

        try:
            submit_button = driver.find_element(
                By.XPATH,
                "//button[contains(., 'Вход')] | "
                "//input[@type='submit' and "
                "(contains(@value, 'Вход') or contains(@value, 'Войти'))]"
            )
            submit_button.click()
        except NoSuchElementException:
            password_field.submit()

        time.sleep(3)
        log(f"URL после входа: {driver.current_url}")
        return True

    except TimeoutException:
        log("Не удалось дождаться формы входа.")
        return False
    except Exception as e:
        log(f"Ошибка при входе: {type(e).__name__}: {e}")
        return False


def get_session_cookies(driver) -> dict:
    return {c["name"]: c["value"] for c in driver.get_cookies()}


# ---------- 2. Прокидываем cookies в requests ----------
_original_request = requests.Session.request
_requests_patched = False
_current_cookies: dict = {}


def _patched_request(self, method, url, **kwargs):
    if _current_cookies:
        existing = kwargs.get("cookies")
        if isinstance(existing, dict):
            merged = dict(existing)
            merged.update(_current_cookies)
            kwargs["cookies"] = merged
        else:
            kwargs["cookies"] = dict(_current_cookies)
    headers = kwargs.get("headers") or {}
    if not hasattr(headers, "setdefault"):
        headers = dict(headers)
    headers.setdefault("User-Agent", USER_AGENT)
    kwargs["headers"] = headers
    return _original_request(self, method, url, **kwargs)


def patch_requests_with_cookies(cookies: dict):
    global _requests_patched
    _current_cookies.clear()
    _current_cookies.update(cookies or {})
    if not _requests_patched:
        requests.Session.request = _patched_request
        _requests_patched = True


# ---------- 2b. Сохранение / загрузка cookies на диск ----------
def load_saved_cookies() -> dict:
    try:
        if COOKIES_FILE.exists():
            data = json.loads(COOKIES_FILE.read_text("utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def save_cookies_to_disk(cookies: dict):
    try:
        if cookies:
            COOKIES_FILE.write_text(
                json.dumps(cookies, ensure_ascii=False, indent=2), "utf-8"
            )
    except Exception:
        pass


def clear_saved_cookies_file():
    try:
        if COOKIES_FILE.exists():
            COOKIES_FILE.unlink()
    except Exception:
        pass


def check_saved_cookies_valid(cookies: dict, timeout=10) -> bool:
    """
    Проверяет, что сохранённые cookies ещё рабочие.
    GET на главную с cookies; ищем признаки авторизованного состояния.
    """
    if not cookies:
        return False
    try:
        resp = requests.get(
            LOGIN_URL,
            cookies=cookies,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200:
            return False
        text_lower = resp.text.lower()
        # Явные маркеры того, что мы залогинены
        if any(m in text_lower for m in ["выход", "выйти", "logout"]):
            return True
        # Если на главной явно видно поле email — значит показана форма входа
        if re.search(
            r'<input[^>]+(?:type=["\']email["\']|name=["\']email["\'])',
            resp.text, re.I,
        ):
            return False
        # Неопределённость — считаем невалидными, чтобы не застрять
        return False
    except Exception:
        return False


# ---------- 3. Утилита очистки HTML ----------
def strip_html(text) -> str:
    if text is None:
        return ""
    text = str(text)
    text = re.sub(r'<\s*(br|/p|/div|/li)\s*/?>', ' ', text, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = html.unescape(text)
    text = text.replace('\xa0', ' ')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n\s*\n+', '\n', text)
    return text.strip()


# ---------- 4. Парсинг ----------
def get_answers_from_test_url(test_url: str, log):
    match = re.search(
        r'https?://([a-z]+)-([a-z]+)\.sdamgia\.ru/test\?id=(\d+)',
        test_url
    )
    if not match:
        log("Не удалось распознать ссылку. Формат: "
            "https://<предмет>-<экзамен>.sdamgia.ru/test?id=<число>")
        return None

    subject = match.group(1)
    test_id = match.group(3)
    log(f"Предмет: {subject}, ID теста: {test_id}")
    log("")

    sdamgia = SdamGIA()

    try:
        problem_ids = sdamgia.get_test_by_id(subject, test_id)
    except Exception as e:
        log(f"Ошибка при получении списка задач: {type(e).__name__}: {e}")
        return None

    if not problem_ids:
        log("В тесте не найдено заданий (возможно, нет доступа — не залогинились?).")
        return None

    log(f"Найдено заданий: {len(problem_ids)}")
    log("")
    log("-" * 40)

    success = 0
    for i, pid in enumerate(problem_ids, 1):
        try:
            problem = sdamgia.get_problem_by_id(subject, pid)
            raw_answer = problem.get('answer', 'Ответ не найден')
            answer = strip_html(raw_answer) or "Ответ не найден"
            log(f"Задание {i} (ID: {pid}):")
            log(f"  Ответ: {answer}")
            log("")
            success += 1
        except Exception as e:
            log(f"Задание {i} (ID: {pid}): ошибка — {e}")
            log("")

    log("-" * 40)
    log(f"✓ Готово: {success} из {len(problem_ids)}.")
    return success, len(problem_ids)


# ============================================================
#                   ГРАФИЧЕСКОЕ ПРИЛОЖЕНИЕ
# ============================================================
class EgeAnswerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("EgeAnswer — помощник")
        root.geometry("950x720")
        root.minsize(720, 500)

        self.queue: "queue.Queue" = queue.Queue()
        self.cookies: dict = {}
        self.busy = False
        self._saved: dict = {}

        self._load_config()
        self._build_ui()
        self._poll_queue()

        # Загружаем сохранённые cookies из файла на старте
        saved_cookies = load_saved_cookies()
        if saved_cookies:
            self.cookies = saved_cookies
            patch_requests_with_cookies(saved_cookies)
            self.log(
                f"✓ Загружены сохранённые cookies ({len(saved_cookies)} шт.) "
                f"из {COOKIES_FILE.name}."
            )
            self.log("  При нажатии «Войти» сначала проверю их актуальность.")
        else:
            self.log("Сохранённых cookies нет — потребуется вход.")

        self.log("")
        self.log("Добро пожаловать! Порядок действий:")
        self.log("  1) Введите email и пароль → «Войти».")
        self.log("     (если сохранённые cookies живы — Selenium не запустится)")
        self.log("  2) Вставьте ссылку на тест (Ctrl+V, ПКМ или кнопка «Вставить»).")
        self.log("  3) Нажмите «Получить ответы».")
        self.log("")

        # Ставим фокус на email при старте
        try:
            self.email_entry.focus_set()
        except Exception:
            pass

    # ---------- Конфиг ----------
    def _load_config(self):
        try:
            if CONFIG_FILE.exists():
                self._saved = json.loads(CONFIG_FILE.read_text("utf-8"))
        except Exception:
            self._saved = {}

    def _save_config(self):
        try:
            data = {
                "email": self.email_var.get().strip(),
                "url": self.url_var.get().strip(),
                "headless": self.headless_var.get(),
                "remember_password": self.remember_pw_var.get(),
            }
            if self.remember_pw_var.get():
                data["password"] = self.password_var.get()
            CONFIG_FILE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), "utf-8"
            )
        except Exception as e:
            self.log(f"⚠ Не удалось сохранить настройки: {e}")

    # ---------- UI ----------
    def _build_ui(self):
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)

        # --- Логин ---
        login_frame = ttk.LabelFrame(self.root, text=" 1. Вход в SdamGIA ", padding=10)
        login_frame.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 5))
        login_frame.columnconfigure(1, weight=1)

        ttk.Label(login_frame, text="Email:").grid(row=0, column=0, sticky="w")
        self.email_var = tk.StringVar(value=self._saved.get("email", DEFAULT_EMAIL))
        self.email_entry = ttk.Entry(login_frame, textvariable=self.email_var)
        self.email_entry.grid(row=0, column=1, sticky="ew", padx=5)

        self.headless_var = tk.BooleanVar(value=self._saved.get("headless", False))
        ttk.Checkbutton(
            login_frame, text="Скрытый браузер (headless)",
            variable=self.headless_var,
        ).grid(row=0, column=2, sticky="w")

        ttk.Label(login_frame, text="Пароль:").grid(
            row=1, column=0, sticky="w", pady=(5, 0)
        )
        self.password_var = tk.StringVar(
            value=self._saved.get("password", DEFAULT_PASSWORD)
        )
        self.password_entry = ttk.Entry(
            login_frame, textvariable=self.password_var, show="•"
        )
        self.password_entry.grid(row=1, column=1, sticky="ew", padx=5, pady=(5, 0))

        opt_frame = ttk.Frame(login_frame)
        opt_frame.grid(row=1, column=2, sticky="w", pady=(5, 0))
        self.show_pw_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            opt_frame, text="Показать", variable=self.show_pw_var,
            command=self._toggle_pw,
        ).pack(side="left")
        self.remember_pw_var = tk.BooleanVar(
            value=self._saved.get("remember_password", False)
        )
        ttk.Checkbutton(
            opt_frame, text="Запомнить", variable=self.remember_pw_var,
        ).pack(side="left", padx=(5, 0))

        login_buttons = ttk.Frame(login_frame)
        login_buttons.grid(row=0, column=3, rowspan=2, sticky="ns", padx=(10, 0))
        self.login_btn = ttk.Button(
            login_buttons, text="Войти", command=self.on_login, width=14
        )
        self.login_btn.pack(fill="x")
        self.forget_btn = ttk.Button(
            login_buttons, text="Забыть cookies",
            command=self.on_forget_cookies, width=14,
        )
        self.forget_btn.pack(fill="x", pady=(5, 0))

        # --- Парсинг ---
        parse_frame = ttk.LabelFrame(self.root, text=" 2. Получение ответов ", padding=10)
        parse_frame.grid(row=1, column=0, sticky="ew", padx=10, pady=5)
        parse_frame.columnconfigure(1, weight=1)

        ttk.Label(parse_frame, text="Ссылка на тест:").grid(row=0, column=0, sticky="w")
        self.url_var = tk.StringVar(value=self._saved.get("url", ""))
        self.url_entry = ttk.Entry(parse_frame, textvariable=self.url_var)
        self.url_entry.grid(row=0, column=1, sticky="ew", padx=5)

        # Кнопка «Вставить» — на случай, если Ctrl+V по каким-то причинам
        # не срабатывает (фокус уехал, нестандартная раскладка и т.п.)
        ttk.Button(
            parse_frame, text="Вставить", width=10,
            command=self._paste_into_url,
        ).grid(row=0, column=2, padx=(0, 5))

        self.parse_btn = ttk.Button(
            parse_frame, text="Получить ответы", command=self.on_parse, width=20
        )
        self.parse_btn.grid(row=0, column=3, padx=(5, 0))

        # --- Контекстное меню и горячие клавиши для всех полей ---
        for entry in (self.email_entry, self.password_entry, self.url_entry):
            self._attach_entry_helpers(entry)

        # --- Вывод ---
        log_frame = ttk.LabelFrame(self.root, text=" Результаты ", padding=10)
        log_frame.grid(row=2, column=0, sticky="nsew", padx=10, pady=(5, 5))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.output = scrolledtext.ScrolledText(
            log_frame, wrap="word", font=("Consolas", 10), state="disabled",
            bg="#fafafa", fg="#1a1a1a",
        )
        self.output.grid(row=0, column=0, sticky="nsew")

        btn_frame = ttk.Frame(log_frame)
        btn_frame.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(btn_frame, text="Копировать всё", command=self.on_copy).pack(side="left")
        ttk.Button(btn_frame, text="Сохранить в файл", command=self.on_save).pack(
            side="left", padx=5
        )
        ttk.Button(btn_frame, text="Очистить", command=self.on_clear).pack(side="left")

        # --- Статус-бар ---
        self.status_var = tk.StringVar(value="Готово")
        status_bar = ttk.Label(
            self.root, textvariable=self.status_var,
            relief="sunken", anchor="w", padding=(8, 4),
        )
        status_bar.grid(row=3, column=0, sticky="ew")

    # ---------- Помощники для полей ввода (paste / context menu) ----------
    def _attach_entry_helpers(self, entry):
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(
            label="Вырезать",
            command=lambda: entry.event_generate("<<Cut>>"),
        )
        menu.add_command(
            label="Копировать",
            command=lambda: entry.event_generate("<<Copy>>"),
        )
        menu.add_command(
            label="Вставить",
            command=lambda: self._paste_to_entry(entry),
        )
        menu.add_separator()
        menu.add_command(
            label="Выделить всё",
            command=lambda: entry.select_range(0, "end"),
        )

        def show_menu(event):
            try:
                entry.focus_set()
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    menu.grab_release()
                except Exception:
                    pass

        entry.bind("<Button-3>", show_menu)   # Windows / Linux
        entry.bind("<Button-2>", show_menu)   # macOS / средняя кнопка

        # Явно вешаем вставку на все популярные комбинации
        entry.bind("<Control-v>", lambda e: (self._paste_to_entry(entry), "break")[1])
        entry.bind("<Control-V>", lambda e: (self._paste_to_entry(entry), "break")[1])
        entry.bind("<Command-v>", lambda e: (self._paste_to_entry(entry), "break")[1])
        entry.bind("<Shift-Insert>", lambda e: (self._paste_to_entry(entry), "break")[1])

        # Выделить всё
        entry.bind("<Control-a>", lambda e: (entry.select_range(0, "end"), "break")[1])
        entry.bind("<Control-A>", lambda e: (entry.select_range(0, "end"), "break")[1])
        entry.bind("<Command-a>", lambda e: (entry.select_range(0, "end"), "break")[1])

    def _paste_to_entry(self, entry):
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            return
        try:
            if entry.selection_present():
                entry.delete("sel.first", "sel.last")
            entry.insert("insert", text)
            entry.icursor("end")
        except Exception:
            pass

    def _paste_into_url(self):
        """Явная вставка в поле URL — по кнопке."""
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            messagebox.showinfo("Буфер пуст", "В буфере обмена нет текста.")
            return
        text = text.strip()
        if not text:
            return
        self.url_var.set(text)
        self.url_entry.icursor("end")
        self.status_var.set("Ссылка вставлена из буфера обмена.")

    def _toggle_pw(self):
        self.password_entry.configure(show="" if self.show_pw_var.get() else "•")

    # ---------- Логирование ----------
    def log(self, text: str):
        ts = time.strftime("%H:%M:%S")
        self.output.configure(state="normal")
        self.output.insert("end", f"[{ts}] {text}\n")
        self.output.see("end")
        self.output.configure(state="disabled")

    # ---------- Обмен с потоками ----------
    def _poll_queue(self):
        try:
            while True:
                msg = self.queue.get_nowait()
                self._handle_message(msg)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _handle_message(self, msg):
        kind = msg[0]
        if kind == "log":
            self.log(msg[1])
        elif kind == "status":
            self.status_var.set(msg[1])
        elif kind == "busy":
            self._set_busy(msg[1])
        elif kind == "cookies":
            self.cookies = msg[1]
            patch_requests_with_cookies(self.cookies)
            save_cookies_to_disk(self.cookies)
            self.log(
                f"✓ Cookies применены к requests и сохранены на диск "
                f"({len(self.cookies)} шт.)."
            )

    def _set_busy(self, busy: bool, status_text: str = None):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for w in (self.login_btn, self.parse_btn, self.forget_btn):
            w.configure(state=state)
        if status_text is not None:
            self.status_var.set(status_text)

    # ---------- Кнопки ----------
    def on_login(self):
        if self.busy:
            return
        email = self.email_var.get().strip()
        password = self.password_var.get()
        if not email or not password:
            messagebox.showwarning("Внимание", "Введите email и пароль.")
            return

        self._save_config()
        self._set_busy(True, "Выполняется вход…")
        self.log("─── Вход ───")

        # Передаём текущие (возможно, загруженные с диска) cookies в поток,
        # чтобы он сначала попробовал их, и только потом запускал Selenium.
        threading.Thread(
            target=self._worker_login,
            args=(email, password, self.headless_var.get(),
                  dict(self.cookies)),
            daemon=True,
        ).start()

    def on_parse(self):
        if self.busy:
            return
        url = self.url_var.get().strip()
        if not url:
            messagebox.showwarning("Внимание", "Введите ссылку на тест.")
            return
        if not self.cookies:
            # Ещё раз попробуем подхватить с диска — вдруг пользователь
            # подложил файл cookies вручную
            saved = load_saved_cookies()
            if saved:
                self.cookies = saved
                patch_requests_with_cookies(saved)
                self.log(
                    f"✓ Cookies подхвачены с диска ({len(saved)} шт.)."
                )
            else:
                if not messagebox.askyesno(
                    "Нет cookies",
                    "Вы ещё не выполнили вход.\nПродолжить без входа?",
                ):
                    return
        self._save_config()
        self._set_busy(True, "Получение ответов…")
        self.log("─── Получение ответов ───")
        threading.Thread(
            target=self._worker_parse, args=(url,), daemon=True
        ).start()

    def on_forget_cookies(self):
        if self.busy:
            return
        if not messagebox.askyesno(
            "Забыть cookies",
            "Удалить сохранённые cookies?\n"
            "При следующем входе будет запущен Selenium.",
        ):
            return
        self.cookies = {}
        patch_requests_with_cookies({})
        clear_saved_cookies_file()
        self.log("🗑 Сохранённые cookies удалены.")
        self.status_var.set("Cookies удалены.")

    def on_copy(self):
        text = self.output.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status_var.set("Скопировано в буфер обмена.")

    def on_save(self):
        text = self.output.get("1.0", "end-1c")
        if not text.strip():
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".txt",
            filetypes=[("Текстовые файлы", "*.txt"), ("Все файлы", "*.*")],
            initialfile="ege_answers.txt",
        )
        if path:
            try:
                Path(path).write_text(text, "utf-8")
                self.status_var.set(f"Сохранено: {path}")
            except Exception as e:
                messagebox.showerror("Ошибка", f"Не удалось сохранить: {e}")

    def on_clear(self):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.configure(state="disabled")

    # ---------- Рабочие потоки ----------
    def _worker_login(self, email: str, password: str, headless: bool,
                      existing_cookies: dict):
        # --- Шаг 1. Сначала пробуем сохранённые cookies ---
        if existing_cookies:
            self.queue.put((
                "log",
                f"Найдены сохранённые cookies ({len(existing_cookies)} шт.). "
                f"Проверяю актуальность…",
            ))
            if check_saved_cookies_valid(existing_cookies):
                patch_requests_with_cookies(existing_cookies)
                self.queue.put(("log", "✓ Сохранённые cookies рабочие. Selenium не нужен."))
                self.queue.put(("cookies", existing_cookies))
                self.queue.put(("status", "Вход по сохранённым cookies выполнен."))
                self.queue.put(("busy", False))
                return
            self.queue.put(("log", "⚠ Сохранённые cookies устарели — выполняю вход заново."))

        # --- Шаг 2. Полноценный вход через Selenium ---
        driver = None
        cookies: dict = {}
        login_ok = False
        try:
            self.queue.put(("log", "Запуск браузера…"))
            driver = create_incognito_driver(headless=headless)

            log_func = lambda m: self.queue.put(("log", m))
            if not login_sdamgia(driver, email, password, log_func):
                self.queue.put(("log", "Вход не выполнен — парсинг отменён."))
                self.queue.put(("status", "Вход не выполнен."))
                return

            cookies = get_session_cookies(driver)
            self.queue.put(("log", f"Получено cookies: {len(cookies)}"))
            login_ok = True
        except Exception as e:
            self.queue.put(("log", f"❌ Ошибка: {type(e).__name__}: {e}"))
            self.queue.put(("status", "Ошибка входа."))
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            self.queue.put(("busy", False))

        if login_ok:
            if cookies:
                self.queue.put(("cookies", cookies))
                self.queue.put(("status", "Вход выполнен. Можно получать ответы."))
            else:
                self.queue.put((
                    "log",
                    "⚠ Cookies пусты — скорее всего, вход не удался.",
                ))
                self.queue.put(("status", "Вход не удался."))

    def _worker_parse(self, test_url: str):
        try:
            log_func = lambda m: self.queue.put(("log", m))
            result = get_answers_from_test_url(test_url, log_func)
            if result is None:
                self.queue.put(("status", "Не удалось получить ответы."))
            else:
                success, total = result
                self.queue.put(("status", f"Готово: {success}/{total}"))
        except Exception as e:
            self.queue.put(("log", f"❌ Ошибка: {type(e).__name__}: {e}"))
            self.queue.put(("status", "Ошибка парсинга."))
        finally:
            self.queue.put(("busy", False))


# ---------- Точка входа ----------
def main():
    root = tk.Tk()
    try:
        style = ttk.Style()
        for theme in ("vista", "clam", "default"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
    except Exception:
        pass
    EgeAnswerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()