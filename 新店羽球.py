import json
from pathlib import Path
from time import sleep
from typing import Optional
from datetime import datetime, timedelta
import time
import traceback

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

import platform
import subprocess
import atexit


class SleepBlocker:
    """
    Cross-OS sleep blocker.
    macOS: launch `caffeinate -dimsu`
    Linux: launch `systemd-inhibit` keep-alive loop
    Windows: call SetThreadExecutionState
    """
    def __init__(self, logger=print):
        self.os = platform.system().lower()
        self.proc = None
        self.logger = logger
        self._win_revert_needed = False

    def activate(self):
        try:
            if "darwin" in self.os or "mac" in self.os:
                # -d: display, -i: idle, -m: disk, -s: system while on AC, -u: user activity
                self.proc = subprocess.Popen(["caffeinate", "-dimsu"])
                self.logger("[INFO] 已啟動 caffeinate，禁止 macOS 休眠")

            elif "linux" in self.os:
                # 以 systemd-inhibit 阻止睡眠：跑一個「每小時睡眠」的無限循環
                cmd = [
                    "systemd-inhibit",
                    "--what=sleep",
                    "--why=ChangjiaBot booking keep-awake",
                    "/bin/sh", "-c", "while true; do sleep 3600; done"
                ]
                try:
                    self.proc = subprocess.Popen(cmd)
                    self.logger("[INFO] 已啟動 systemd-inhibit，禁止 Linux 睡眠")
                except FileNotFoundError:
                    self.logger("[WARN] 找不到 systemd-inhibit，無法在 Linux 上自動禁止睡眠")

            elif "windows" in self.os:
                # 使用 Win32 API
                import ctypes
                ES_CONTINUOUS       = 0x80000000
                ES_SYSTEM_REQUIRED  = 0x00000001
                ES_DISPLAY_REQUIRED = 0x00000002
                ret = ctypes.windll.kernel32.SetThreadExecutionState(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
                )
                if ret == 0:
                    self.logger("[WARN] Windows SetThreadExecutionState 呼叫失敗")
                else:
                    self._win_revert_needed = True
                    self.logger("[INFO] 已設定 Windows 防休眠（系統+顯示）")

            else:
                self.logger(f"[WARN] 未知作業系統：{self.os}，略過防休眠")

        except Exception as e:
            self.logger(f"[WARN] 啟用防休眠時發生例外：{e}")

        # 確保程式離開時自動清理
        atexit.register(self.deactivate)

    def deactivate(self):
        # 關掉 caffeinate / systemd-inhibit
        try:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                self.proc = None
                self.logger("[INFO] 已解除 caffeinate/systemd-inhibit 防休眠")
        except Exception:
            pass

        # Windows 恢復預設
        if self._win_revert_needed and "windows" in self.os:
            try:
                import ctypes
                ES_CONTINUOUS = 0x80000000
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
                self.logger("[INFO] 已恢復 Windows 預設休眠行為")
            except Exception:
                pass
            finally:
                self._win_revert_needed = False


class ChangjiaBot:
    BASE_URL = "https://changjia.sporetrofit.com/"
    VERSION = "v1.5.6 (home-wait+refresh, date+time retry with slot-check)"

    def __init__(self, config_path: str = "config.json"):
        self.config = self._load_config(config_path)

        # flags / options
        self.headless = bool(self.config.get("headless", False))
        self.cookies_file = self.config.get("cookies_file", "cookies.json")
        self.reserve_at_str = self.config.get("reserve_at", "").strip()
        self.is_test = bool(self.config.get("test", 0))
        self.do_submit = bool(self.config.get("submit", 0))
        self.do_invoice = bool(self.config.get("invoice", 1))
        self.log_file = self.config.get("log_file", "changjia.log")

        # 等待參數
        self.ping_interval_sec = int(self.config.get("ping_interval_sec", 30))
        self.pre_nav_seconds = int(self.config.get("pre_nav_seconds", 60))
        self.keepalive_refresh_interval_sec = int(
            self.config.get("keepalive_refresh_interval_sec", 120)
        )

        # selenium
        self.driver = self._create_driver(self.headless)
        self.wait = WebDriverWait(self.driver, 10)  # default wait

        # 翻月按鈕備援 selector
        self.next_month_selectors = [
            ".fc-myNextButton-button",
            "button.fc-myNextButton-button",
            "button[title='>']",
            ".fc-next-button",
        ]

    # ===========================
    # Utils
    # ===========================
    def _log(self, msg: str):
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line)
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _load_config(self, path: str) -> dict:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"找不到 {path}，請先建立 config.json")
        with p.open("r", encoding="utf-8") as f:
            return json.load(f)

    def _create_driver(self, headless: bool = False):
        options = webdriver.ChromeOptions()
        options.page_load_strategy = "eager"
        if headless:
            options.add_argument("--headless=new")
        driver = webdriver.Chrome(
            service=Service(ChromeDriverManager().install()), options=options
        )
        driver.maximize_window()
        driver.set_page_load_timeout(20)
        return driver

    def _quick_settle(self, dom_timeout: int = 3, seconds: float = 0.25):
        time.sleep(seconds)
        try:
            WebDriverWait(self.driver, dom_timeout).until(
                lambda d: d.execute_script("return document.readyState")
                in ("complete", "interactive")
            )
        except Exception:
            pass
        try:
            self.wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
        except Exception:
            pass
        try:
            WebDriverWait(self.driver, 5).until(
                EC.invisibility_of_element_located(
                    (By.CSS_SELECTOR, "div.swal2-container[style*='display: grid']")
                )
            )
        except Exception:
            pass

    def _scroll_to_bottom(self):
        """把視窗滾到最下面（外層 window 的 scroll）。"""
        try:
            self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        except Exception:
            pass
    # ===========================
    # Time helpers
    # ===========================
    def _build_target_time(self, hhmm: str) -> Optional[datetime]:
        try:
            h, m = map(int, hhmm.split(":"))
        except Exception:
            self._log(f"[INFO] reserve_at 格式不對 ({hhmm})，略過等時間")
            return None
        now = datetime.now()
        target = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        return target

    # ===========================
    # Keepalive 等待策略（首頁等待＋refresh）
    # ===========================
    def _wait_on_home_until_pre_nav(self, target_dt: datetime, pre_nav_seconds: int):
        """
        1) 在首頁等待到 target_dt - pre_nav_seconds
        2) 等待期間以 refresh() 作 keep-alive（避免 session 失效）
        3) 進入 pre-nav window 後不再 refresh，避免被導回首頁
        """
        self._log(
            f"[INFO] 在首頁等待到 {target_dt:%Y-%m-%d %H:%M:%S} 前 {pre_nav_seconds}s 再進場"
        )

        # 確保在首頁
        self.driver.get(self.BASE_URL)
        self._quick_settle()

        last_refresh = 0.0
        while True:
            now = datetime.now()
            diff = (target_dt - now).total_seconds()
            if diff <= pre_nav_seconds:
                self._log("[INFO] 進入 pre-nav 視窗，停止 refresh，準備前往目標場地")
                return

            # 保持登入：在首頁 refresh（不跳頁）
            if now.timestamp() - last_refresh >= self.keepalive_refresh_interval_sec:
                self._log("[INFO] 首頁 refresh 以保持登入")
                try:
                    self.driver.refresh()
                    self._quick_settle()

                    # --- 新增：Refresh 後檢查登入狀態 ---
                    if not self.is_logged_in():
                        self._log("[WARN] Refresh 後發現登出，嘗試使用 cookies 重新登入...")
                        if Path(self.cookies_file).exists():
                            try:
                                self.load_cookies()
                                self.driver.refresh()  # 再次刷新以套用 cookies
                                self._quick_settle()
                                if self.is_logged_in():
                                    self._log("[INFO] 使用 cookies 重新登入成功。")
                                else:
                                    self._log("[ERROR] 使用 cookies 後仍然無法登入，後續流程可能失敗。")
                            except Exception as cookie_err:
                                self._log(f"[ERROR] 載入 cookies 時發生錯誤: {cookie_err}")
                        else:
                            self._log("[ERROR] Cookies 檔案不存在，無法自動重新登入。")
                    # --- 檢查結束 ---
                except Exception as e:
                    self._log(f"[WARN] 首頁 refresh 發生問題：{e}")
                last_refresh = now.timestamp()

            # 離目標時間越近，sleep 越短
            if diff > 300:
                time.sleep(min(self.ping_interval_sec, diff - pre_nav_seconds))
            else:
                time.sleep(
                    min(0.5, diff - pre_nav_seconds if diff > pre_nav_seconds else 0.2)
                )

    def _wait_inside_venue_until_target(self, target_dt: datetime):
        """
        進場並 start_reserve() 預載 calendar 後，等到 target_dt 到點才執行點日。
        在這個階段不做 refresh，以避免被導回首頁或 DOM 重置。
        """
        while True:
            now = datetime.now()
            diff = (target_dt - now).total_seconds()
            if diff <= 0:
                return
            time.sleep(min(0.1, diff))

    def _handle_invalid_request_popup(self, timeout=3):
        """如果出現 'Invalid request 3' 的視窗就自動按 OK，沒出現就直接返回 False。"""
        from selenium.common.exceptions import TimeoutException
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
        from selenium.webdriver.support import expected_conditions as EC

        # 先試原生 alert()
        try:
            alert = WebDriverWait(self.driver, timeout).until(EC.alert_is_present())
            text = alert.text or ""
            if "Invalid request 3" in text:
                self._log(f"[WARN] 收到 alert『{text}』，已按下 OK")
                alert.accept()
                return True
            else:
                alert.dismiss()
                return False
        except TimeoutException:
            pass

        # 再檢查 HTML popup
        try:
            popup = WebDriverWait(self.driver, timeout).until(
                EC.visibility_of_element_located(
                    (By.XPATH, "//*[contains(normalize-space(.), 'Invalid request 3')]")
                )
            )

            try:
                ok_btn = popup.find_element(
                    By.XPATH, ".//button[normalize-space(text())='OK']"
                )
            except Exception:
                ok_btn = self.driver.find_element(
                    By.XPATH, "//button[normalize-space(text())='OK']"
                )

            try:
                ok_btn.click()
            except Exception:
                self.driver.execute_script("arguments[0].click();", ok_btn)

            self._log("[WARN] 偵測到『Invalid request 3』視窗，已自動按下 OK")
            return True

        except TimeoutException:
            return False
        except Exception as e:
            self._log(f"[ERROR] 處理 Invalid request 視窗時發生例外: {e}")
            return False
    # ===========================
    # Cookie / login
    # ===========================
    def save_cookies(self, path: Optional[str] = None):
        path = path or self.cookies_file
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.driver.get_cookies(), f, ensure_ascii=False, indent=2)

    def load_cookies(self, path: Optional[str] = None):
        path = path or self.cookies_file
        with open(path, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        for c in cookies:
            self.driver.add_cookie(c)

    def is_logged_in(self) -> bool:
        try:
            self.driver.get(self.BASE_URL + "My/")
            self._quick_settle()
            return "未登入" not in self.driver.page_source
        except Exception:
            return False

    def do_login_flow(self):
        username = self.config.get("username", "")
        password = self.config.get("password", "")
        if not username or not password:
            raise ValueError("config.json 缺少 username/password")

        self._log("[INFO] 開始登入流程…")
        self.driver.get(self.BASE_URL)
        self.wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))

        self.wait.until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, "a.bar-item.D_My"))
        ).click()
        self.wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))

        self.wait.until(
            EC.element_to_be_clickable((By.LINK_TEXT, "登入/註冊"))
        ).click()
        self.wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))

        self.wait.until(
            EC.element_to_be_clickable(
                (By.CSS_SELECTOR, "input.btn.btn-login[value='登入']")
            )
        ).click()
        self.wait.until(EC.presence_of_element_located((By.ID, "inputEmailAccount")))

        acc = self.driver.find_element(By.ID, "inputEmailAccount")
        acc.clear()
        acc.send_keys(username)

        pwd = self.driver.find_element(By.ID, "inputPassword")
        pwd.clear()
        pwd.send_keys(password)

        captcha_input = self.driver.find_element(By.ID, "verification_code")
        code = input("請看瀏覽器上的驗證碼圖片，輸入驗證碼: ").strip()
        captcha_input.clear()
        captcha_input.send_keys(code)

        self.driver.find_element(
            By.CSS_SELECTOR, "input.btn.btn-login[value='登入']"
        ).click()

        try:
            tmp_wait = WebDriverWait(self.driver, 3)
            tmp_wait.until(
                EC.visibility_of_element_located((By.CSS_SELECTOR, "div.swal2-popup"))
            )
            try:
                self.driver.find_element(
                    By.CSS_SELECTOR, "button.swal2-confirm"
                ).click()
            except Exception:
                pass
        except Exception:
            self._log("[INFO] 登入後沒有看到 Swal 視窗，略過確認。")

        self._log("[INFO] 登入流程完成（或已送出登入表單）")

    # ===========================
    # Nav to court
    # ===========================
    def go_home(self):
        self._log("[INFO] 導航至首頁...")
        self.driver.get(self.BASE_URL)
        self._quick_settle()

    def open_xdsc_fast(self):
        try:
            self.wait.until(EC.presence_of_element_located((By.ID, "XDSCForm")))
            self.driver.execute_script("document.getElementById('XDSCForm').submit();")
            self._quick_settle()
            self._log("[INFO] 新店頁大致載完")

            self.wait.until(
                EC.presence_of_element_located(
                    (By.ID, "XDSC_LocationSub_BADMINTONForm")
                )
            )
            self.driver.execute_script(
                "document.getElementById('XDSC_LocationSub_BADMINTONForm').submit();"
            )
            self._quick_settle()
            self._log("[INFO] 羽球列表大致載完")

        except Exception as e:
            self._log(f"[ERROR] open_xdsc_fast 失敗: {e}")
            raise RuntimeError("無法導航至羽球列表")

    def click_badminton_court(self):
        cfg = self.config
        try:
            self.wait.until(
                EC.presence_of_element_located((By.ID, "BADMINTON_table"))
            )
        except TimeoutException:
            self._log("[ERROR] 等待 10 秒後，羽球場列表 (BADMINTON_table) 仍未載入。")
            raise RuntimeError("羽球場列表載入失敗")

        form_id = cfg.get("target_court_form_id")
        if form_id:
            self._log(f"[INFO] 使用 court Form ID: {form_id}")
            self.driver.execute_script(
                f"document.getElementById('{form_id}').submit();"
            )
            self._quick_settle()
            return

        target_name = cfg.get("target_court")
        if not target_name:
            raise ValueError("config.json 缺少 target_court / target_court_form_id")

        self._log(f"[INFO] 依據名稱搜尋場館: {target_name}")
        cards = self.driver.find_elements(
            By.CSS_SELECTOR, "#BADMINTON_table .listSectionIcon2"
        )
        for card in cards:
            label = (
                card.find_element(
                    By.CSS_SELECTOR, ".listSectionIconTextTop2 label.bold"
                )
                .text.strip()
            )
            if label == target_name:
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block: 'center'});", card
                )
                try:
                    card.click()
                except Exception:
                    self.driver.execute_script("arguments[0].click();", card)
                self._quick_settle()
                return

        raise RuntimeError(f"找不到 {target_name}")

    # ===========================
    # Reservation flow
    # ===========================
    def start_reserve(self):
        """進入預約頁（calendar 載入）。"""
        try:
            self.wait.until(EC.presence_of_element_located((By.TAG_NAME, "body")))
        except Exception:
            pass

        clicked = False
        try:
            btn = self.wait.until(
                EC.element_to_be_clickable(
                    (By.CSS_SELECTOR, "button.reserve_button")
                )
            )
            btn.click()
            clicked = True
        except Exception:
            try:
                self.driver.execute_script(
                    "document.getElementById('reserve_Form').submit();"
                )
                clicked = True
            except Exception:
                self._log("[INFO] 找不到『開始預約』按鈕/表單")
                return

        if not clicked:
            self._log("[INFO] 無法進入預約頁")
            return

        try:
            calendar_el = self.wait.until(
                EC.presence_of_element_located((By.ID, "calendar"))
            )
            self._smart_scroll_into_view(calendar_el)
            self._log("[INFO] 已進入預約頁，看到 calendar 並置中。")
        except Exception:
            self._log("[INFO] 已按『開始預約』，但暫時看不到 calendar")

    def _smart_scroll_into_view(self, el):
        try:
            viewport_h = self.driver.get_window_size().get("height", 800)
            rect = self.driver.execute_script(
                """
                const e = arguments[0].getBoundingClientRect();
                return {top:e.top, bottom:e.bottom};
                """,
                el,
            )
            ok = 80 <= rect["top"] and rect["bottom"] <= viewport_h - 80
            if not ok:
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", el
                )
                self.driver.execute_script("window.scrollBy(0,-60);")
        except Exception:
            try:
                self.driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'});", el
                )
                self.driver.execute_script("window.scrollBy(0,-60);")
            except Exception:
                pass

    def _verify_date_pick_success(self, target_date: str, timeout: float = 2.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            ok = False
            try:
                el = self.driver.find_element(By.ID, "timeTable")
                if el.is_displayed():
                    ok = True
            except Exception:
                pass
            try:
                s = self.driver.find_element(By.ID, "selectDate").text.strip()
                if s == target_date:
                    ok = True
            except Exception:
                pass
            try:
                cell = self.driver.find_element(
                    By.CSS_SELECTOR, f"td.fc-daygrid-day[data-date='{target_date}']"
                )
                cls = (cell.get_attribute("class") or "").lower()
                if any(
                    k in cls for k in ("fc-day-clicked", "is-selected", "selected")
                ):
                    ok = True
            except Exception:
                pass

            if ok:
                return True
            time.sleep(0.1)
        return False

    def _get_current_calendar_month_str(self) -> str:
        """
        從日曆的標題 (e.g., '12/2025') 讀取並格式化為 'YYYY-MM'。
        這比讀取單一 cell 的 data-date 更可靠。
        """
        title_el = self.driver.find_element(By.CSS_SELECTOR, "h2.fc-toolbar-title")
        title_text = title_el.text.strip()  # e.g., "12/2025"

        parts = title_text.split('/')
        if len(parts) != 2:
            raise ValueError(f"無法解析日曆標題格式: '{title_text}'")

        month, year = parts[0], parts[1]
        return f"{year}-{month.zfill(2)}"



    def _goto_next_month_and_wait(self, timeout: float = 10.0) -> bool:
        try:
            # 在讀取任何日曆內容前，先確保日曆標題存在
            WebDriverWait(self.driver, 3).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "h2.fc-toolbar-title"))
            )
            before_month = self._get_current_calendar_month_str()
        except Exception as e:
            # 如果連日曆標題都找不到，就無法翻頁，直接回報失敗
            self._log(f"[ERROR] 嘗試翻月前，找不到日曆標題，無法繼續。錯誤: {e}")
            return False

        next_btn = None
        for sel in self.next_month_selectors:
            try:
                # 這裡的 wait 時間可以稍微縮短
                next_btn = WebDriverWait(self.driver, 5).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, sel))
                )
                break
            except Exception:
                pass
        if not next_btn:
            self._log("[ERROR] 找不到『下一個月』按鈕")
            return False

        try:
            self._smart_scroll_into_view(next_btn)
        except Exception:
            pass

        try:
            self.driver.execute_script("arguments[0].click();", next_btn)
        except Exception:
            try:
                next_btn.click()
            except Exception:
                self._log("[ERROR] 『下一個月』無法點擊")
                return False

        end = time.time() + timeout
        while time.time() < end:
            try:
                cur = self._get_current_calendar_month_str()
                if cur != before_month:
                    return True
            except Exception:
                pass
            time.sleep(0.1)

        self._log("[ERROR] 點擊『下一個月』後月份未改變")
        return False


    def _click_date_if_exists(self, target_date: str) -> bool:
        try:
            #WebDriverWait(self.driver, 5).until(
            #cell = self.wait.until(
            cell = WebDriverWait(self.driver,1).until(
                EC.presence_of_element_located(
                    (By.CSS_SELECTOR, f"td.fc-daygrid-day[data-date='{target_date}']")
                )
            )
        except TimeoutException:
            return False

        # 灰不可點？（pointer-events:none）
        try:
            a = cell.find_element(By.CSS_SELECTOR, "a.fc-daygrid-day-number")
            style = (a.get_attribute("style") or "").replace(" ", "").lower()
            if "pointer-events:none" in style:
                return False
        except NoSuchElementException:
            return False

        #try:
        #    self.driver.execute_script(
        #        "arguments[0].scrollIntoView({block:'center'});", cell
        #    )
        #    time.sleep(0.2)
        #except Exception:
        #    pass
        # 先移到視野中間
        try:
            self._smart_scroll_into_view(cell)
        except Exception:
            pass

        # 先點 a
        try:
            a.click()
        except Exception:
            try:
                self.driver.execute_script("arguments[0].click();", a)
            except Exception:
                try:
                    self.driver.execute_script("arguments[0].click();", cell)
                except Exception:
                    return False

        if self._verify_date_pick_success(target_date, timeout=1.5):
            return True

        # 再點一次 td
        try:
            self.driver.execute_script("arguments[0].click();", cell)
        except Exception:
            pass
        return self._verify_date_pick_success(target_date, timeout=1.0)

    def _normalize_reserve_date(self) -> Optional[str]:
        """把 config.reserve_date 統一成 'YYYY-MM-DD'，沒有就回 None。"""
        raw_date = self.config.get("reserve_date", "")
        if not raw_date:
            return None
        date_str = raw_date.strip().split("T", 1)[0].replace("/", "-")
        parts = date_str.split("-")
        if len(parts) == 3:
            y, m, d = parts[0], parts[1].zfill(2), parts[2].zfill(2)
            return f"{y}-{m}-{d}"
        return date_str

    def _wait_for_calendar_and_get_month(self, max_retries: int = 2, refresh_wait: float = 2.0) -> str:
        """
        一個更強健的函式，用於等待日曆載入並取得月份。
        如果第一次等待失敗，會嘗試刷新頁面後重試。
        """
        for attempt in range(1, max_retries + 1):
            try:
                self._log(f"[DEBUG] 等待日曆標題出現 (第 {attempt} 次嘗試)...")
                # 等待日曆標題出現
                WebDriverWait(self.driver, 3).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "h2.fc-toolbar-title"))
                )
                # 如果成功等到，就呼叫現有函式來解析並回傳月份
                return self._get_current_calendar_month_str()
            except TimeoutException:
                self._log(f"[WARN] 第 {attempt} 次等待日曆標題逾時。")
                if attempt < max_retries:
                    self._log("[WARN] 正在刷新頁面並重試...")
                    self.driver.refresh()
                    time.sleep(refresh_wait)  # 給予頁面刷新後基本的載入時間
                else:
                    self._log("[ERROR] 刷新後仍無法載入日曆標題。")
                    raise  # 將 TimeoutException 重新拋出，讓外層處理

        # 如果迴圈結束還沒成功，這理論上不會發生，但作為保險
        raise TimeoutException("在所有重試後，依然無法找到日曆標題。")

    def select_reserve_date(self) -> bool:
        target_date = self._normalize_reserve_date()
        if not target_date:
            self._log("[INFO] config 沒有 reserve_date，略過選日期")
            return False

        # --- 預先判斷月份邏輯 ---
        try:
            # 1. 使用新的、更強健的函式來等待並取得月份
            current_month_str = self._wait_for_calendar_and_get_month()
            target_month_str = target_date[:7]

            # 2. 如果目標月份 > 當前顯示月份，就先翻頁
            if target_month_str > current_month_str:
                self._log(f"[INFO] 目標月份 ({target_month_str}) > 當前月份 ({current_month_str})，直接翻頁。")
                if not self._goto_next_month_and_wait(timeout=10.0):
                    self._log("[ERROR] 預期翻頁失敗，後續流程可能出錯。")
                else:
                    self._log("[INFO] 已成功翻至下一個月。")

            # 如果目標月份 < 當前顯示月份，代表網頁狀態不對，報錯
            elif target_month_str < current_month_str:
                self._log(f"[ERROR] 目標月份 ({target_month_str}) 小於當前顯示月份 ({current_month_str})，無法往回翻頁。")
                return False

        except Exception as e:
            self._log(f"[WARN] 預先判斷月份時發生嚴重錯誤，將採用備援邏輯。錯誤: {e}")
            # 如果連刷新重試都失敗，就退回到舊的「先點再說」邏輯
            pass
        # --- 判斷邏輯結束 ---

        # 無論是否翻過頁，都執行點擊日期的嘗試
        if self._click_date_if_exists(target_date):
            self._log(f"[INFO] 已成功點擊日期 {target_date}")
            return True

        # 如果第一次點擊失敗，可能是因為預判斷月份時出錯，
        # 這裡再給一次翻頁的機會，作為備援。
        self._log("[INFO] 未直接點到日期，嘗試備援翻頁...")
        if self._goto_next_month_and_wait(timeout=10.0):
            if self._click_date_if_exists(target_date):
                self._log(f"[INFO] 備援翻頁後，已成功點擊日期 {target_date}")
                return True

        self._log(f"[ERROR] 所有嘗試結束後，仍無法點擊 {target_date}，可能該日期未開放。")
        return False

    def _parse_target_time_label(self):
        """把 config.target_time_slot 轉成 (label_str, hour_int)。"""
        target = self.config.get("target_time_slot")
        if not target:
            return None, None

        if target.isdigit():
            hour = int(target)
            start = f"{hour:02d}:00"
            end = f"{hour + 1:02d}:00"
            label = f"{start} - {end}"
            return label, hour
        else:
            label = target.strip()
            try:
                hour = int(label.split(":")[0])
            except Exception:
                hour = None
            return label, hour

    def select_time_slot(self) -> bool:
        """
        回傳:
          True  = 成功找到並勾選目標 time slot
          False = 找不到 timeTable 或找不到目標 slot（交給外層 retry）
        """
        target_label, hour = self._parse_target_time_label()
        if not target_label:
            self._log("[INFO] config 沒有 target_time_slot，略過選時間")
            return False

        # 不等，直接看 timeTable 在不在
        try:
            table = self.driver.find_element(By.ID, "timeTable")
            if not table.is_displayed():
                self._log("[DEBUG] timeTable 存在但尚未顯示")
                return False
        except Exception:
            self._log("[DEBUG] timeTable 尚未出現")
            return False

        def click_badge_by_text(text_part: str) -> bool:
            """不等待，直接撈當下所有 badge，看有沒有符合文字的，有就點。"""
            try:
                badges = self.driver.find_elements(
                    By.CSS_SELECTOR, "span.badge.rounded-pill.bg-warning"
                )
                for b in badges:
                    if text_part in b.text:
                        try:
                            b.click()
                        except Exception:
                            self.driver.execute_script("arguments[0].click();", b)
                        return True
            except Exception:
                pass
            return False

        # 先用 badge 篩時段（如果有）
        clicked_badge = False
        if hour is not None:
            if 6 <= hour < 12:
                clicked_badge = click_badge_by_text("06-12")
            elif 12 <= hour < 18:
                clicked_badge = click_badge_by_text("12-18")
            elif 18 <= hour < 22:
                clicked_badge = click_badge_by_text("18-22")
            else:
                clicked_badge = click_badge_by_text("全時段")

        if not clicked_badge:
            self._log("[DEBUG] 此輪未使用時段篩選 badge（直接找 label）")

        self._scroll_to_bottom()
        # 不用 WebDriverWait，直接抓當下所有 label
        try:
            labels = self.driver.find_elements(
                By.XPATH,
                f"//div[@id='timeTable']//label[contains(text(), '{target_label}')]",
            )
            if not labels:
                self._log(f"[DEBUG] 此輪在 timeTable 裡找不到「{target_label}」")
                return False

            label_element = labels[0]
            row = label_element.find_element(
                By.XPATH, "./ancestor::div[contains(@class, 'timeSlot')]"
            )
            matched_input = row.find_element(By.CSS_SELECTOR, "input[type='checkbox']")
            if not matched_input.is_selected():
                try:
                    matched_input.click()
                except Exception:
                    self.driver.execute_script("arguments[0].click();", matched_input)

            self._log(f"[INFO] 已選擇時間段：{target_label}")
            return True

        except Exception as e:
            self._log(f"[DEBUG] 選擇時間段時發生例外（當輪視為失敗，交由 retry 處理）: {e}")
            return False

    def select_date_time_with_retries(self, max_tries: int = 20, retry_sleep: float = 0.5) -> bool:
        """
        日期 + 時間整合重試（以次數為主）：

        每一輪：
          1) select_reserve_date()
          2) 等 1 秒 → 滾到最下面
          3) select_time_slot()

        如果 select_time_slot() 回傳 False，
        視為「可能 time slot 還沒載完或日期沒真的吃到」，sleep 後重來。
        """
        self._log(f"[INFO] 日期+時間 選擇開始（最多重試 {max_tries} 次，間隔={retry_sleep}s）")

        for i in range(1, max_tries + 1):
            self._log(f"[INFO] 日期+時間 選擇第 {i} 次嘗試")

            # 先點日期
            date_ok = self.select_reserve_date()
            if not date_ok:
                self._log("[WARN] 此輪日期選擇失敗，稍後重試日期+時間")
                if i < max_tries:
                    time.sleep(retry_sleep)
                continue

            # ✅ 日期選完後：等 1 秒，然後把滾輪移到最下面
            self._log("[DEBUG] 日期已選取，等待 1 秒後滾到最底再選時間")
            time.sleep(1.0)

            # 再選時間
            time_ok = self.select_time_slot()
            if time_ok:
                self._log(f"[INFO] 日期+時間 選擇成功（第 {i} 次）")
                return True

            # 沒選到時間 → 可能 time slot 還沒載入 / 網頁 lag，再重試一輪
            if i < max_tries:
                self._log("[WARN] 未選到目標 time slot，稍後重新點日期+時間")
                time.sleep(retry_sleep)
            else:
                self._log("[ERROR] 已達最大重試次數，仍未成功選到日期+時間")

        return False
    # ===========================
    # 後續步驟
    # ===========================
    def click_next_step(self):
        try:
            btn = self.wait.until(
                EC.element_to_be_clickable((By.ID, "confirmBtn"))
            )
            self._smart_scroll_into_view(btn)
            try:
                btn.click()
            except Exception:
                self.driver.execute_script("arguments[0].click();", btn)
            self._log("[INFO] 已點擊「下一步」按鈕")
        except TimeoutException:
            self._log("[ERROR] 等待 10 秒後找不到「下一步」按鈕")

    def click_agreement(self):
        try:
            chk = self.wait.until(
                EC.element_to_be_clickable(
                    (By.CSS_SELECTOR, "input[name='agreement']")
                )
            )
            self._smart_scroll_into_view(chk)
            if not chk.is_selected():
                self.driver.execute_script("arguments[0].click();", chk)
            self._log("[INFO] 已勾選『我已同意』")
        except TimeoutException:
            self._log("[ERROR] 等待 10 秒後，『我已同意』checkbox 仍然找不到或不可點擊。")

    def submit_order(self, allow_retry: bool = True):
        btn_selector = (By.CSS_SELECTOR, "button[onclick='reserve()']")
        try:
            btn = self.wait.until(EC.element_to_be_clickable(btn_selector))
            try:
                btn.click()
            except Exception:
                self.driver.execute_script("arguments[0].click();", btn)
            self._log("[INFO] 已點擊「送出訂單」按鈕")
        except TimeoutException:
            self._log(
                "[ERROR] 送出訂單按鈕未變可點擊，嘗試直接 submit pay_Form..."
            )
            try:
                self.driver.execute_script(
                    "document.getElementById('pay_Form').submit();"
                )
                self._log("[INFO] 已直接送出 pay_Form")
            except Exception as e:
                self._log(f"[ERROR] 備援 submit pay_Form 失敗: {e}")

        # === 新增：送出後檢查是否有 Invalid request 3 視窗 ===
        try:
            has_popup = self._handle_invalid_request_popup(timeout=3)
        except Exception as e:
            self._log(f"[ERROR] 檢查/處理 Invalid request 視窗時發生例外: {e}")
            has_popup = False

        # 如果有 Invalid request 3，而且還允許 retry，就再送一次（只一次）
        if has_popup and allow_retry:
            self._log(
                "[WARN] 出現『Invalid request 3』，按下 OK 後將再嘗試送出訂單一次..."
            )
            # 再送一次，但這次不再重試，避免無限 loop
            return self.submit_order(allow_retry=False)

    def fill_invoice(self):
        carrier = self.config.get("mobile_carrier", "").strip()
        try:
            select_el = self.wait.until(
                EC.presence_of_element_located((By.ID, "invoiceType"))
            )
        except TimeoutException:
            self._log("[ERROR] 等待 10 秒後找不到 invoiceType，下次手動填")
            return
        sel = Select(select_el)
        if carrier:
            try:
                sel.select_by_value("mobileCarrier")
                self._log("[INFO] 已選擇『手機載具』")
                carrier_input = self.wait.until(
                    EC.visibility_of_element_located(
                        (By.ID, "mobileCarrierNumber")
                    )
                )
                carrier_input.clear()
                carrier_input.send_keys(carrier)
                self._log("[INFO] 載具已填入")
            except Exception:
                self._log("[INFO] 無法選『手機載具』或填寫失敗，改『個人發票』")
                try:
                    sel.select_by_value("personal")
                except Exception:
                    pass
        else:
            try:
                sel.select_by_value("personal")
                self._log("[INFO] 未設定載具，已選『個人發票』")
            except Exception:
                self._log("[INFO] 找不到『個人發票』選項")

    # ===========================
    # Main
    # ===========================
    def run(self):
        self._log(f"[INFO] ChangjiaBot {self.VERSION} 啟動")

        # --- 防休眠：一開始就啟動 ---
        self._sleep_blocker = SleepBlocker(logger=self._log)
        self._sleep_blocker.activate()

        try:
            # 1) 初始開站
            self.driver.get(self.BASE_URL)
            self._quick_settle()

            # 2) Cookies / 登入
            logged_in = False
            if self.config.get("use_cookies", True) and Path(self.cookies_file).exists():
                self.load_cookies(self.cookies_file)
                self.driver.refresh()
                self._quick_settle()
                logged_in = self.is_logged_in()

            if not logged_in:
                self.do_login_flow()
                self.save_cookies(self.cookies_file)

            # 3) 若設定了 reserve_at，先在首頁等待到 pre-nav 時點
            if self.reserve_at_str and not self.is_test:
                target_dt = self._build_target_time(self.reserve_at_str)
                if target_dt:
                    self._wait_on_home_until_pre_nav(
                        target_dt, self.pre_nav_seconds
                    )
            else:
                self._log("[INFO] test=1 或未設定 reserve_at → 不在首頁等待")

            # 4) 進場：首頁 → 新店頁 → 羽球列表 → 目標場地
            self._log("[INFO] 進場：首頁 → 新店頁 → 羽球列表 → 目標場地")
            self.go_home()
            self.open_xdsc_fast()
            self.click_badminton_court()

            # 5) 若有 reserve_at，等到時間到再執行選日
            if self.reserve_at_str and not self.is_test:
                target_dt = self._build_target_time(self.reserve_at_str)
                if target_dt:
                    self._wait_inside_venue_until_target(target_dt)

            # 6) 立即預載預約頁（calendar）
            self.start_reserve()
            time.sleep(0.5)
            # 7) 到點 → 快速完成預約（帶日期+時間重試）
            start_ts = time.time()
            ok = self.select_date_time_with_retries(
            max_tries=20, retry_sleep=0.5
            )
            if not ok:
                self._log("[ERROR] 日期+時間 選擇失敗，後續中止。")
                input("流程結束（失敗），按 Enter 關閉瀏覽器…")
                return

            self.click_next_step()
            self.click_agreement()

            if self.do_submit:
                time.sleep(0.2)
                self.submit_order()
                if self.do_invoice:
                    self.fill_invoice()
                else:
                    self._log("[INFO] invoice=0 → 不填發票")
            else:
                self._log("[INFO] submit=0 → 已到同意頁，不送出訂單。")

            elapsed = time.time() - start_ts
            self._log(f"[INFO] 預約流程耗時約 {elapsed:.2f} 秒")
            input("流程結束，按 Enter 關閉瀏覽器…")

        except Exception as e:
            try:
                self.driver.save_screenshot("critical_error.png")
            except Exception:
                pass
            self._log(
                f"[CRITICAL] 發生未處理的例外: {e}。已嘗試儲存截圖 'critical_error.png'"
            )
            self._log(traceback.format_exc())
            input("發生嚴重錯誤，按 Enter 關閉瀏覽器…")

        finally:
            # --- 瀏覽器關掉前後，確實解除防休眠 ---
            try:
                self.driver.quit()
            finally:
                try:
                    self._sleep_blocker.deactivate()
                except Exception:
                    pass


if __name__ == "__main__":
    bot = ChangjiaBot("config.json")
    bot.run()
