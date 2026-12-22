import base64
import json
import time
import asyncio
import aiohttp
import os
import re
import random
import traceback
import shutil
import io
import uuid
import unicodedata
import importlib
import sys
from importlib import metadata as importlib_metadata
from pathlib import Path
from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api.message_components import Node, Nodes, Image, Plain, At

try:
    from PIL import Image as PILImage, ImageOps as PILImageOps
except ImportError:
    PILImage = None
    PILImageOps = None

CACHE_DIR = Path("data/plugin_data/astrbot_jm_new/cache").absolute()

@register("astrbot_jm_new", "X", "小祥找本", "v1.0.6")
class XiaoXiangJM(Star):
    def __init__(self, context: Context, config: dict = None):
        super().__init__(context)
        cfg = config or {}
        self.image_cmd = str(cfg.get("image_cmd", "小祥找本")).strip()
        self.text_cmd = str(cfg.get("text_cmd", "小祥搜本")).strip()
        self.download_cmd = str(cfg.get("download_cmd", "小祥下本")).strip()
        self.enable_download = cfg.get("enable_download", True)
        
        self.enable_private_whitelist = cfg.get("enable_private_whitelist", True)
        self.private_whitelist = [str(q).strip() for q in cfg.get("private_whitelist", []) if str(q).strip()]
        self.search_disabled = [str(g).strip() for g in cfg.get("search_disabled_groups", []) if str(g).strip()]
        
        self.whitelist_blocked_msg = ["您不在私聊白名单中，无法使用该功能。"]
        self.disabled_msg = ["此群已禁用。"]
        self.download_disabled_msg = ["下载功能已关闭。"]
        
        self.scene_group_disabled_search = str(cfg.get("scene_group_disabled_search", "有人试图在禁用的群聊里进行搜本，请拒绝他。"))
        self.scene_group_disabled_image = str(cfg.get("scene_group_disabled_image", "有人试图在禁用的群聊里进行识图找本，请拒绝他。"))
        self.scene_group_disabled_download = str(cfg.get("scene_group_disabled_download", "有人试图在禁用的群聊里进行下载，请拒绝他。"))
        self.scene_download_disabled = str(cfg.get("scene_download_disabled", "有人试图使用下载功能，但该功能已被管理员关闭，请拒绝他。"))
        
        self.ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
        self.timeout = int(cfg.get("timeout", 30))
        self.download_lock = asyncio.Lock()

        # jmcomic 更新检测
        self.min_jmcomic_version = str(cfg.get("min_jmcomic_version", "2.7.16") or "2.7.16").strip()
        self.update_notice_enabled = bool(cfg.get("update_notice_enabled", True))
        try:
            self.update_notice_cooldown = max(0, int(cfg.get("update_notice_cooldown", 21600)))
        except Exception:
            self.update_notice_cooldown = 21600
        try:
            self.update_check_interval = max(300, int(cfg.get("update_check_interval", 86400)))
        except Exception:
            self.update_check_interval = 86400
        self.auto_update_jmcomic = bool(cfg.get("auto_update_jmcomic", True))
        self._latest_jmcomic_version = None
        self._jmcomic_update_notice_last = {}
        self._jmcomic_update_task = None
        self._jmcomic_auto_install_lock = asyncio.Lock()
        self._jmcomic_auto_install_running = False
        self._jmcomic_auto_install_last_attempt = 0.0
        self._jmcomic_auto_install_last_error = None
        self._jmcomic_auto_install_last_success = None
        
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.clean_all_cache_now()
        asyncio.create_task(self.clean_garbage_cache_task())

        available, current_version, import_error = self._get_loaded_jmcomic()
        if available:
            logger.info(f"【小祥找本】当前加载的 jmcomic 版本: {current_version}")
        else:
            logger.warning(f"【小祥找本】jmcomic 未加载: {import_error}")
        if self.update_notice_enabled or self.auto_update_jmcomic:
            self._jmcomic_update_task = asyncio.create_task(self.jmcomic_update_check_loop())

    @staticmethod
    def _version_tuple(v):
        nums = re.findall(r"\d+", str(v or ""))
        parts = [int(x) for x in nums[:3]]
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)

    @staticmethod
    def _get_loaded_jmcomic():
        try:
            mod = importlib.import_module("jmcomic")
            return True, str(getattr(mod, "__version__", "") or "未知"), None
        except Exception as e:
            return False, None, f"{type(e).__name__}: {e}"

    @staticmethod
    def _get_installed_jmcomic_version():
        try:
            return str(importlib_metadata.version("jmcomic"))
        except Exception:
            return None

    def _jmcomic_auto_target(self):
        installed = self._get_installed_jmcomic_version()
        available, loaded, _ = self._get_loaded_jmcomic()
        latest = self._latest_jmcomic_version
        if latest and (
            not installed or self._version_tuple(latest) > self._version_tuple(installed)
        ):
            return f"jmcomic=={latest}", latest
        if (not available) or self._version_tuple(loaded) < self._version_tuple(self.min_jmcomic_version):
            if not installed or self._version_tuple(installed) < self._version_tuple(self.min_jmcomic_version):
                return f"jmcomic>={self.min_jmcomic_version}", self.min_jmcomic_version
        return None, None

    async def _auto_update_jmcomic_if_needed(self):
        if not self.auto_update_jmcomic:
            return
        if self._jmcomic_auto_install_running:
            return
        if time.time() - self._jmcomic_auto_install_last_attempt < 60:
            return
        async with self._jmcomic_auto_install_lock:
            if self._jmcomic_auto_install_running:
                return
            if time.time() - self._jmcomic_auto_install_last_attempt < 60:
                return
            spec, target = self._jmcomic_auto_target()
            if not spec:
                return
            self._jmcomic_auto_install_running = True
            self._jmcomic_auto_install_last_attempt = time.time()
            self._jmcomic_auto_install_last_error = None
            try:
                env = os.environ.copy()
                env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
                env["PIP_NO_INPUT"] = "1"
                cmd = [
                    sys.executable, "-m", "pip", "install", "--upgrade",
                    "--disable-pip-version-check", "--no-input", spec,
                ]
                logger.info(f"【小祥找本】开始自动更新 jmcomic: {spec}")
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                )
                try:
                    out, _ = await asyncio.wait_for(proc.communicate(), timeout=180)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    raise RuntimeError("pip install 超时（180 秒）")
                text = (out or b"").decode("utf-8", errors="replace")
                if text:
                    tail = "\n".join(text.strip().splitlines()[-8:])
                    logger.info(f"【小祥找本】自动更新 jmcomic 输出:\n{tail}")
                if proc.returncode != 0:
                    raise RuntimeError(f"pip install 返回码 {proc.returncode}")
                try:
                    importlib_metadata.invalidate_caches()
                    importlib.invalidate_caches()
                except Exception:
                    pass
                self._jmcomic_auto_install_last_success = target
                logger.info(f"【小祥找本】jmcomic {target} 已自动安装，需要重启 AstrBot 后生效")
            except Exception as e:
                self._jmcomic_auto_install_last_error = f"{type(e).__name__}: {e}"
                logger.error(f"【小祥找本】自动更新 jmcomic 失败: {self._jmcomic_auto_install_last_error}")
            finally:
                self._jmcomic_auto_install_running = False

    async def _fetch_latest_jmcomic_version(self):
        urls = [
            "https://pypi.org/pypi/jmcomic/json",
            "https://pypi.doubanio.com/pypi/jmcomic/json",
        ]
        headers = {"User-Agent": self.ua}
        timeout = aiohttp.ClientTimeout(total=10, connect=5)
        for url in urls:
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url, headers=headers) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json(content_type=None)
                        latest = str((data.get("info") or {}).get("version") or "").strip()
                        if latest:
                            self._latest_jmcomic_version = latest
                            logger.info(f"【小祥找本】PyPI jmcomic 最新版本: {latest}")
                            return latest
            except Exception as e:
                logger.debug(f"读取 jmcomic 最新版本失败({url}): {e}")
        return None

    async def jmcomic_update_check_loop(self):
        while True:
            try:
                await self._fetch_latest_jmcomic_version()
            except Exception as e:
                logger.debug(f"检查 jmcomic 最新版本失败: {e}")
            try:
                await self._auto_update_jmcomic_if_needed()
            except Exception as e:
                logger.debug(f"自动更新 jmcomic 失败: {e}")
            await asyncio.sleep(self.update_check_interval)

    def _maybe_update_notice(self, key, msg):
        now = time.time()
        last = self._jmcomic_update_notice_last.get(key, 0)
        if self.update_notice_cooldown > 0 and now - last < self.update_notice_cooldown:
            return None
        self._jmcomic_update_notice_last[key] = now
        return msg

    def _check_jmcomic_update_notice(self, is_download, notice_key):
        available, version, import_error = self._get_loaded_jmcomic()
        installed = self._get_installed_jmcomic_version()
        installed_v = self._version_tuple(installed) if installed else (0, 0, 0)
        loaded_v = self._version_tuple(version) if available else (0, 0, 0)
        pending_restart = bool(installed and installed_v > loaded_v)
        auto_running = self._jmcomic_auto_install_running
        auto_failed = bool(self.auto_update_jmcomic and self._jmcomic_auto_install_last_error)

        if not available:
            if installed and pending_restart:
                msg = (
                    f"🔄 jmcomic {installed} 已安装，但当前进程仍未加载成功；"
                    f"请重启 AstrBot，若仍失败请检查依赖。"
                )
            elif auto_running:
                msg = "⏳ 小祥找本正在后台自动安装 jmcomic，请稍后重启 AstrBot。"
            elif auto_failed:
                msg = (
                    f"❌ 小祥找本缺少 jmcomic，自动安装失败。"
                    f"请管理员手动安装 jmcomic>={self.min_jmcomic_version} 后重启 AstrBot。"
                )
            elif self.auto_update_jmcomic:
                msg = (
                    f"❌ 小祥找本缺少 jmcomic，将在后台自动安装；"
                    f"安装完成后请重启 AstrBot。"
                )
            else:
                msg = (
                    f"❌ 小祥找本缺少 jmcomic 依赖，无法使用。"
                    f"请管理员在 AstrBot 后台安装 jmcomic>={self.min_jmcomic_version} 后重启 AstrBot。"
                )
            return True, msg

        version_text = str(version)
        if loaded_v < self._version_tuple(self.min_jmcomic_version):
            if pending_restart:
                msg = (
                    f"🔄 jmcomic {installed} 已安装，当前进程仍在使用 {version_text}，"
                    f"请重启 AstrBot 后生效。"
                )
            elif auto_running:
                msg = (
                    f"⏳ jmcomic 版本过低（当前 {version_text}），正在后台自动更新，"
                    f"请稍后重启 AstrBot。"
                )
            elif auto_failed:
                msg = (
                    f"⚠️ jmcomic 版本过低（当前 {version_text}），自动更新失败。"
                    f"请管理员手动更新到 >= {self.min_jmcomic_version} 后重启 AstrBot。"
                )
            elif self.auto_update_jmcomic:
                msg = (
                    f"⏳ jmcomic 版本过低（当前 {version_text}），将在后台自动更新；"
                    f"完成后请重启 AstrBot。"
                )
            else:
                msg = (
                    f"⚠️ 小祥找本需要更新 jmcomic：当前 {version_text}，"
                    f"要求 >= {self.min_jmcomic_version}。"
                    f"请在 AstrBot 后台更新依赖后重启 AstrBot。"
                )
            if is_download:
                return True, msg
            return False, self._maybe_update_notice(notice_key, msg)

        if pending_restart:
            msg = (
                f"🔄 jmcomic {installed} 已安装，当前进程仍使用 {version_text}，"
                f"请重启 AstrBot 后生效。"
            )
            return False, self._maybe_update_notice(notice_key, msg)

        if (
            self.update_notice_enabled
            and self._latest_jmcomic_version
            and self._version_tuple(self._latest_jmcomic_version) > loaded_v
        ):
            latest = self._latest_jmcomic_version
            if auto_failed:
                msg = (
                    f"⚠️ 检测到 jmcomic 新版本 {latest}，但自动更新失败，"
                    f"请管理员手动更新。"
                )
            elif auto_running:
                msg = (
                    f"⏳ 正在后台自动更新 jmcomic 到 {latest}，"
                    f"完成后请重启 AstrBot。"
                )
            elif self.auto_update_jmcomic:
                msg = (
                    f"⏳ 检测到 jmcomic 新版本 {latest}，将自动更新；"
                    f"完成后请重启 AstrBot。"
                )
            else:
                msg = (
                    f"💡 小祥找本检测到 jmcomic 有新版本 {latest}"
                    f"（当前 {version_text}），建议更新。"
                )
            return False, self._maybe_update_notice(notice_key, msg)
        return False, None

    async def get_persona_reply(self, event: AstrMessageEvent, scene: str, fallback_msgs: list):
        try:
            umo = event.unified_msg_origin
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
            if not provider_id: raise ValueError("未配置对话模型")
            llm_resp = await self.context.llm_generate(chat_provider_id=provider_id, prompt=scene)
            reply = llm_resp.completion_text.strip()
            if reply: 
                return reply.replace('"', '').replace('“', '').replace('”', '')
        except Exception as e:
            logger.warning(f"LLM 生成语录失败，使用本地兜底: {e}")
        return random.choice(fallback_msgs)

    def clean_all_cache_now(self):
        for item in CACHE_DIR.iterdir():
            if item.name == '.gitkeep': continue
            try:
                if item.is_dir(): shutil.rmtree(item, ignore_errors=True)
                else: item.unlink(missing_ok=True)
            except Exception: pass

    async def _cleanup_stale_cache_once(self):
        async with self.download_lock:
            now = time.time()
            for item in CACHE_DIR.iterdir():
                if item.name == '.gitkeep': continue
                if now - item.stat().st_mtime > 300:
                    if item.is_dir(): shutil.rmtree(item, ignore_errors=True)
                    else: item.unlink(missing_ok=True)

    async def clean_garbage_cache_task(self):
        while True:
            try:
                await self._cleanup_stale_cache_once()
            except Exception: pass
            await asyncio.sleep(600)

    def deep_find(self, obj, target_keys):
        results = []
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in target_keys and v: results.append(v)
                results.extend(self.deep_find(v, target_keys))
        elif isinstance(obj, list):
            for item in obj: results.extend(self.deep_find(item, target_keys))
        return results

    def get_similarity(self, item):
        score = item.get("score") or item.get("similarity")
        if score is not None:
            try:
                val = float(str(score).replace("%", ""))
                if val <= 1.0 and val > 0: val *= 100
                return val
            except: pass
        scores = self.deep_find(item, ["score", "similarity", "best_similarity", "work_best_similarity"])
        for s in scores:
            try:
                val = float(str(s).replace("%", ""))
                if val <= 1.0 and val > 0: val *= 100
                if val > 0: return val
            except: pass
        return 0.0

    def extract_all_texts(self, obj, results):
        if isinstance(obj, str):
            s = obj.strip()
            if len(s) > 1 and not s.isdigit():
                lower_s = s.lower()
                if not any(x in lower_s for x in [".webp", ".jpg", ".png", ".gif", "http", "www.", "nhentai", "soutubot"]):
                    results.append(s)
        elif isinstance(obj, dict):
            for v in obj.values(): self.extract_all_texts(v, results)
        elif isinstance(obj, list):
            for item in obj: self.extract_all_texts(item, results)

    def extract_candidates(self, raw_strings):
        if not raw_strings: return []
        candidates = []
        jp_lines = [s for s in raw_strings if re.search(r'[\u3040-\u30ff\u4e00-\u9fff]', s)]
        for line in (jp_lines if jp_lines else raw_strings):
            text = re.sub(r'\[[^\]]*\]|【[^】]*】', ' ', line)
            text = re.sub(r'[\(（]\s*C\d+\s*[\)）]|\bC\d{2,3}\b', ' ', text)
            text = re.sub(r'[\(（][^\)）]*(?:COMIC|Vol\.\d+|雑誌|\d{4}[-年]\d{1,2}[月号]|DL版|Digital|中国翻訳|汉化|漢化|無修正|英訳|Chinese|ZH|Translation)[^\)）]*[\)）]', ' ', text, flags=re.I)
            
            # 去除尾部类似于 1-5 或 第1话 的后缀
            text = re.sub(r'\s+\d+(-\d+)?$', '', text)
            text = re.sub(r'\s+第?\d+[话話卷巻]$', '', text)
            
            pure = re.sub(r'[\(（][^\)）]*[\)）]', ' ', text)
            pure = re.split(r'[~～]', re.sub(r'\s+', ' ', pure).strip())[0].strip()
            if len(pure) >= 2: candidates.append(pure)
            keep = re.split(r'[~～]', re.sub(r'\s+', ' ', text).strip())[0].strip()
            if len(keep) >= 2: candidates.append(keep)
            
        kill_words = ["english", "chinese", "japanese", "language", "translation", "original"]
        final_candidates = []
        for c in candidates:
            cl = c.lower()
            if cl in kill_words: continue
            if c.isdigit(): continue
            if c not in final_candidates:
                final_candidates.append(c)
                
        return final_candidates

    # ================= 【jmcomic 搜索与下载】 =================
    def search_jm(self, keyword):
        if len(keyword) < 2: return False, "❌ 词太短"
        try:
            from jmcomic import JmOption
            client = JmOption.default().new_jm_client()
            page = client.search_site(search_query=keyword, page=1)
            if page.total == 0:
                return False, "❌ 无结果"
            for aid, title in page.iter_id_title():
                album = client.get_album_detail(aid)
                authors = ", ".join(album.author) if isinstance(album.author, list) else str(album.author)
                return True, (aid, title, authors, 1.0)
            return False, "❌ 无结果"
        except Exception as e:
            return False, f"❌ 报错: {str(e)}"

    def fetch_album_info(self, album_id):
        try:
            from jmcomic import JmOption
            client = JmOption.default().new_jm_client()
            album = client.get_album_detail(album_id)
            title = getattr(album, "title", "") or getattr(album, "name", "") or "未知作品"
            episodes = []
            for idx, ep in enumerate(getattr(album, "episode_list", None) or []):
                pid = getattr(ep, "photo_id", None) or getattr(ep, "id", None)
                if not pid:
                    continue
                name = getattr(ep, "name", None) or getattr(ep, "title", None) or f"第{idx + 1}话"
                episodes.append({"id": str(pid), "name": str(name)})
            if not episodes:
                episodes.append({"id": str(album_id), "name": "完整本"})
            return title, episodes
        except Exception as e:
            logger.error(f"获取相册章节失败: {e}")
            return "获取失败", []

    def download_single_chapter(self, photo_id, temp_dir):
        try:
            from jmcomic import JmOption
            option = JmOption.default()
            option.dir_rule.base_dir = str(temp_dir)
            option.download_photo(photo_id)
        except Exception as e:
            logger.error(f"底层下载单章 {photo_id} 失败: {e}")
            return []

        img_exts = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
        all_files = [f for f in temp_dir.rglob('*') if f.suffix.lower() in img_exts and f.is_file()]
        if not all_files:
            logger.warning(f"章节 {photo_id} 下载完成但没有图片文件")
            return []

        def sort_key(f):
            m = re.search(r'(\d+)', f.name)
            return int(m.group(1)) if m else 999999999

        all_files.sort(key=sort_key)
        temp_pics = []
        for idx, f in enumerate(all_files):
            new_name = temp_dir / f"temp_{uuid.uuid4().hex}_{idx:04d}.jpg"
            if PILImage:
                try:
                    img = PILImage.open(f).convert("RGB")
                    img.thumbnail((1080, 1080))
                    img.save(new_name, format="JPEG", quality=90, optimize=True)
                    temp_pics.append(str(new_name))
                except Exception:
                    temp_pics.append(str(f))
            else:
                temp_pics.append(str(f))
        return temp_pics

    def create_long_image(self, img_paths, out_path):
        if not PILImage: return False
        try:
            images = [PILImage.open(p) for p in img_paths]
            target_width, resized_images, total_height = 1080, [], 0
            for img in images:
                w, h = img.size
                if w != target_width:
                    new_h = int(h * (target_width / w))
                    img = img.resize((target_width, new_h), PILImage.Resampling.LANCZOS)
                resized_images.append(img)
                total_height += img.size[1]
            long_img = PILImage.new("RGB", (target_width, total_height), (255, 255, 255))
            y_offset = 0
            for img in resized_images:
                long_img.paste(img, (0, y_offset))
                y_offset += img.size[1]
            long_img.save(out_path, format="JPEG", quality=90, optimize=True)
            return True
        except Exception as e: 
            logger.error(f"拼接长图失败: {e}")
            return False

    def _soutubot_headers(self):
        return {
            "User-Agent": self.ua,
            "Accept": "application/json",
            "Accept-Language": "zh-CN",
            "Referer": "https://soutubot.moe/",
        }

    def _prepare_soutubot_image(self, img_bytes):
        try:
            if not PILImage:
                return img_bytes, "image/jpeg", "search.jpg"
            with PILImage.open(io.BytesIO(img_bytes)) as im:
                fmt = str(im.format or "").upper()
                need_convert = fmt != "JPEG" or max(im.size) > 4096 or len(img_bytes) > 5 * 1024 * 1024
                if not need_convert:
                    return img_bytes, "image/jpeg", "search.jpg"
                if PILImageOps:
                    im = PILImageOps.exif_transpose(im)
                if getattr(im, "is_animated", False):
                    try:
                        im.seek(0)
                    except Exception:
                        pass
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    bg = PILImage.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.getchannel("A"))
                    im = bg
                else:
                    im = im.convert("RGB")
                im.thumbnail((3072, 3072), PILImage.Resampling.LANCZOS)
                out = io.BytesIO()
                im.save(out, format="JPEG", quality=92, optimize=True)
                return out.getvalue(), "image/jpeg", "search.jpg"
        except Exception as e:
            logger.warning(f"识图图片预处理失败，按原图上传: {e}")
            return img_bytes, "image/jpeg", "search.jpg"

    @staticmethod
    def _soutubot_form(img_bytes, content_type, filename):
        form = aiohttp.FormData()
        form.add_field("file", img_bytes, filename=filename, content_type=content_type)
        form.add_field("factor", "1.2")
        return form

    async def _soutubot_fetch_result(self, session, result_id):
        headers = self._soutubot_headers()
        headers["Referer"] = f"https://soutubot.moe/results/{result_id}"
        async with session.get(f"https://soutubot.moe/api/results/{result_id}", headers=headers) as resp:
            if resp.status != 200:
                raise RuntimeError(f"获取识图结果 HTTP {resp.status}")
            return await resp.json(content_type=None)

    async def _soutubot_job_search(self, img_bytes, content_type, filename):
        base = "https://soutubot.moe"
        job_id = str(uuid.uuid4())
        headers = self._soutubot_headers()
        timeout = aiohttp.ClientTimeout(total=max(15, min(self.timeout, 20)))
        deadline = time.monotonic() + max(45, min(120, self.timeout * 2))
        async with aiohttp.ClientSession(timeout=timeout) as session:
            uploaded = False
            last_error = None
            for attempt in range(2):
                try:
                    form = self._soutubot_form(img_bytes, content_type, filename)
                    form.add_field("image_processing_enabled", "true")
                    form.add_field("metadata_mode", "display")
                    form.add_field("top_k", "25")
                    async with session.post(f"{base}/api/search/jobs/{job_id}", data=form, headers=headers) as resp:
                        text = await resp.text()
                        if resp.status < 200 or resp.status >= 300:
                            raise RuntimeError(f"上传 HTTP {resp.status}: {text[:120]}")
                        json.loads(text)
                        uploaded = True
                        break
                except Exception as e:
                    last_error = e
                    logger.warning(f"识图上传第 {attempt + 1} 次失败: {type(e).__name__}: {e}")
                    try:
                        async with session.get(f"{base}/api/search/jobs/{job_id}", headers=headers) as resp:
                            if resp.status == 200:
                                state = (await resp.json(content_type=None)).get("state")
                                if state:
                                    uploaded = True
                                    break
                    except Exception:
                        pass
                    await asyncio.sleep(2 ** attempt)
            if not uploaded:
                raise RuntimeError(f"识图上传失败: {last_error}")

            while time.monotonic() < deadline:
                try:
                    async with session.get(f"{base}/api/search/jobs/{job_id}", headers=headers) as resp:
                        if resp.status == 404:
                            raise RuntimeError("识图任务不存在")
                        if resp.status != 200:
                            raise RuntimeError(f"轮询 HTTP {resp.status}")
                        status = await resp.json(content_type=None)
                except Exception as e:
                    last_error = e
                    logger.warning(f"识图轮询失败: {type(e).__name__}: {e}")
                    await asyncio.sleep(2)
                    continue
                state = status.get("state")
                if state == "completed":
                    payload = status.get("result")
                    if not payload and status.get("result_id"):
                        payload = await self._soutubot_fetch_result(session, status["result_id"])
                    if payload:
                        return payload
                    raise RuntimeError("识图完成但没有返回结果")
                if state == "failed":
                    raise RuntimeError(f"识图任务失败: {status.get('error')}")
                await asyncio.sleep(1)
            raise RuntimeError(f"识图任务超时: {last_error}")

    async def _soutubot_legacy_search(self, img_bytes, content_type, filename):
        base = "https://soutubot.moe"
        headers = self._soutubot_headers()
        timeout = aiohttp.ClientTimeout(total=max(15, min(self.timeout, 25)))
        async with aiohttp.ClientSession(timeout=timeout) as session:
            payload = None
            last_error = None
            for attempt in range(3):
                ts = int(time.time())
                sig = str(ts * ts + len(self.ua) ** 2 + 3331358690401)
                api_key = base64.b64encode(sig.encode()).decode()[::-1].replace("=", "")
                post_headers = dict(headers)
                post_headers["X-API-KEY"] = api_key
                try:
                    form = self._soutubot_form(img_bytes, content_type, filename)
                    async with session.post(f"{base}/api/search", data=form, headers=post_headers) as resp:
                        text = await resp.text()
                        if resp.status != 200:
                            raise RuntimeError(f"HTTP {resp.status}: {text[:120]}")
                        payload = json.loads(text)
                    break
                except Exception as e:
                    last_error = e
                    logger.warning(f"旧识图接口第 {attempt + 1} 次失败: {type(e).__name__}: {e}")
                    await asyncio.sleep(2 ** attempt)
            if payload is None:
                raise RuntimeError(f"旧识图接口失败: {last_error}")
            if payload.get("results") or payload.get("data"):
                return payload
            result_id = payload.get("result_id")
            if not result_id:
                return payload
            result_headers = self._soutubot_headers()
            result_headers["Referer"] = f"https://soutubot.moe/results/{result_id}"
            for attempt in range(3):
                try:
                    async with session.get(f"{base}/api/results/{result_id}", headers=result_headers) as resp:
                        if resp.status != 200:
                            raise RuntimeError(f"结果 HTTP {resp.status}")
                        return await resp.json(content_type=None)
                except Exception as e:
                    last_error = e
                    logger.warning(f"获取旧识图结果第 {attempt + 1} 次失败: {type(e).__name__}: {e}")
                    await asyncio.sleep(2 ** attempt)
            raise RuntimeError(f"获取旧识图结果失败: {last_error}")

    async def _soutubot_search(self, img_bytes):
        prepared, content_type, filename = await asyncio.to_thread(self._prepare_soutubot_image, img_bytes)
        errors = []
        try:
            data = await self._soutubot_job_search(prepared, content_type, filename)
            if data is not None:
                return data, None
        except Exception as e:
            errors.append(f"job: {e}")
            logger.warning(f"新识图接口失败: {type(e).__name__}: {e}")
        try:
            data = await self._soutubot_legacy_search(prepared, content_type, filename)
            if data is not None:
                return data, None
        except Exception as e:
            errors.append(f"old: {e}")
            logger.warning(f"旧识图接口失败: {type(e).__name__}: {e}")
        return None, " | ".join(errors)

    @filter.regex(r".+")
    async def on_message(self, event: AstrMessageEvent):
        message_str = event.message_str.strip()
        group_id = event.get_group_id()
        sender_id = str(event.get_sender_id())
        is_dl_cmd = message_str.startswith(self.download_cmd)
        is_txt_cmd = message_str.startswith(self.text_cmd)
        is_img_cmd = (message_str == self.image_cmd)
        is_plugin_cmd = is_dl_cmd or is_txt_cmd or is_img_cmd

        if is_plugin_cmd and self.enable_private_whitelist and len(self.private_whitelist) > 0:
            if sender_id not in self.private_whitelist:
                msg = random.choice(self.whitelist_blocked_msg)
                if not group_id: yield event.plain_result(msg)
                else: yield event.chain_result([At(qq=sender_id), Plain(f" {msg}")])
                return

        if is_plugin_cmd and group_id and str(group_id) in self.search_disabled:
            if is_dl_cmd: 
                msg = await self.get_persona_reply(event, self.scene_group_disabled_download, self.disabled_msg)
            elif is_txt_cmd: 
                msg = await self.get_persona_reply(event, self.scene_group_disabled_search, self.disabled_msg)
            else: 
                msg = await self.get_persona_reply(event, self.scene_group_disabled_image, self.disabled_msg)
            yield event.plain_result(msg)
            return

        if is_plugin_cmd:
            notice_key = str(group_id) if group_id else f"private:{sender_id}"
            blocked, update_notice = self._check_jmcomic_update_notice(is_dl_cmd, notice_key)
            if update_notice:
                yield event.plain_result(update_notice)
            if blocked:
                return

        if is_dl_cmd:
            if not self.enable_download:
                msg = await self.get_persona_reply(event, self.scene_download_disabled, self.download_disabled_msg)
                if not group_id: yield event.plain_result(msg)
                else: yield event.chain_result([At(qq=sender_id), Plain(f" {msg}")])
                return
                
            keyword = message_str[len(self.download_cmd):].strip()
            album_id = ""
            raw_msg = event.message_obj.raw_message.get("message", [])
            segs = json.loads(raw_msg) if isinstance(raw_msg, str) else raw_msg
            reply_id = next((x.get("data", {}).get("id") for x in segs if isinstance(x, dict) and x.get("type") == "reply"), None)
            if reply_id:
                msg_data = await event.bot.call_action("get_msg", message_id=int(reply_id))
                raw_text = ""
                def walk_text(obj):
                    nonlocal raw_text
                    if isinstance(obj, dict):
                        if obj.get("type") == "text": raw_text += obj.get("data", {}).get("text", "")
                        for v in obj.values(): walk_text(v)
                    elif isinstance(obj, list):
                        for it in obj: walk_text(it)
                walk_text(msg_data)
                match = re.search(r'JM号[:：]\s*(\d+)', raw_text) or re.search(r'JM(\d+)', raw_text, re.IGNORECASE)
                if match: album_id = match.group(1)
                
            if not album_id and keyword:
                kw_norm = unicodedata.normalize('NFKC', keyword)
                match = re.search(r'(\d+)', kw_norm)
                if match: album_id = match.group(1)
                
            if not album_id:
                msg = "⚠️ 未从你的输入中提取到有效的 JM号，请发送纯数字或带JM前缀的数字。"
                if not group_id: yield event.plain_result(msg)
                else: yield event.chain_result([At(qq=sender_id), Plain(f" {msg}")])
                return

            if self.download_lock.locked():
                msg = "⚠️ 当前有其他人在下载中，已为你加入队列，请耐心等待前面的人下载完..."
                if not group_id: yield event.plain_result(msg)
                else: yield event.chain_result([At(qq=sender_id), Plain(f" {msg}")])

            async with self.download_lock:
                if not group_id: 
                    yield event.plain_result(f"正在后台准备，即将按序逐章下载并发送 JM{album_id}...")
                else: 
                    yield event.plain_result(f"正在后台准备，即将按序逐章下载并私发给你...")
                
                try:
                    album_title, episodes = await asyncio.to_thread(self.fetch_album_info, album_id)
                    if not episodes:
                        yield event.plain_result("❌ 未能获取到章节列表。")
                        return
                        
                    target_user_id = int(sender_id)
                    risk_blocked = False     
                    no_permission = False    
                    sent_count = 0
                    
                    try:
                        bot_info = await event.bot.call_action("get_login_info")
                        self_id = int(bot_info.get("user_id"))
                        bot_name = bot_info.get("nickname", "小祥找本")
                    except Exception:
                        self_id = getattr(event, 'self_id', 10000)
                        if isinstance(self_id, str) and self_id.isdigit(): self_id = int(self_id)
                        bot_name = "小祥找本"

                    for i, ep in enumerate(episodes):
                        photo_id = ep["id"]
                        ep_name = ep["name"]
                        
                        try:
                            temp_dir = CACHE_DIR / f"JM_{album_id}_{i}_{uuid.uuid4().hex}"
                            if temp_dir.exists(): shutil.rmtree(temp_dir)
                            temp_dir.mkdir(parents=True, exist_ok=True)
                        
                            logger.info(f"【小祥排查】开始下载单章：{ep_name}，ID：{photo_id}")
                            temp_pics = await asyncio.to_thread(self.download_single_chapter, photo_id, temp_dir)
                        
                            if not temp_pics:
                                logger.error(f"【小祥排查】章节 {ep_name} 没有下载到图片")
                                continue
                            
                            idx_str = str(i + 1)
                            clean_name = re.sub(r'\s+', ' ', ep_name).strip()
                        
                            if clean_name and (idx_str in clean_name or f"第{idx_str}话" in clean_name):
                                text_header = clean_name
                            elif clean_name:
                                text_header = f"第{idx_str}话 {clean_name}"
                            else:
                                text_header = f"第{idx_str}话"

                            long_pics = []
                            for k in range(0, len(temp_pics), 10):
                                sub_chunk = temp_pics[k:k+10]
                                out_path = str(temp_dir / f"long_{uuid.uuid4().hex}.jpg")
                                if self.create_long_image(sub_chunk, out_path):
                                    long_pics.append(out_path)
                                else:
                                    long_pics.extend(sub_chunk)
                                
                            nodes_data = []
                            nodes_data.append({
                                "type": "node",
                                "data": {
                                    "user_id": self_id,
                                    "nickname": bot_name,
                                    "content": [{"type": "text", "data": {"text": text_header}}]
                                }
                            })
                        
                            for p in long_pics:
                                content = [{"type": "image", "data": {"file": f"file://{p}"}}]
                                nodes_data.append({"type": "node", "data": {"user_id": self_id, "nickname": bot_name, "content": content}})
                                
                            try:
                                if group_id:
                                    await event.bot.call_action("send_private_msg", user_id=target_user_id, group_id=int(group_id), message=[{"type": "text", "data": {"text": f"正在发送【{text_header}】..."}}])
                                    await asyncio.sleep(1.5)
                                    await event.bot.call_action("send_private_forward_msg", user_id=target_user_id, group_id=int(group_id), messages=nodes_data)
                                else:
                                    await event.bot.call_action("send_private_forward_msg", user_id=target_user_id, messages=nodes_data)

                                logger.info(f"【小祥排查】{text_header} 合并转发发送成功")
                                sent_count += 1
                                await asyncio.sleep(2)
                            except Exception as e:
                                logger.error(f"【小祥排查】{text_header} 私聊发图失败: {e}")
                                if not risk_blocked and not no_permission:
                                    try:
                                        await event.bot.call_action("send_private_msg", user_id=target_user_id, group_id=int(group_id) if group_id else None, message=[{"type": "text", "data": {"text": "（探测消息，请忽略）"}}])
                                        risk_blocked = True
                                    except Exception:
                                        no_permission = True
                                    
                            if no_permission: break
                        finally:
                            if temp_dir.exists(): shutil.rmtree(temp_dir, ignore_errors=True)
                            
                    if no_permission:
                        if group_id: yield event.chain_result([At(qq=sender_id), Plain(" ⚠️ 私发失败，请添加小祥后私聊获取。")])
                        else: yield event.plain_result("⚠️ 私聊发图失败。")
                    elif risk_blocked:
                        if group_id: yield event.chain_result([At(qq=sender_id), Plain(" ❌ 图片被风控拦截。")])
                        else: yield event.plain_result("❌ 图片被风控拦截。")
                    elif sent_count > 0 and group_id:
                        yield event.chain_result([At(qq=sender_id), Plain(" ✅ 本子已全部私聊发送，请查收。")])
                    elif sent_count == 0:
                        err_msg = " ❌ 没有下载到图片，请管理员检查 jmcomic 版本或禁漫接口。"
                        if group_id: yield event.chain_result([At(qq=sender_id), Plain(err_msg)])
                        else: yield event.plain_result(err_msg.strip())
                        
                except Exception as e:
                    logger.error(f"【小祥排查】串行任务崩溃: {traceback.format_exc()}")
                    yield event.plain_result(f"❌ 下载出错：{e}")
            return

        if is_txt_cmd:
            keyword = message_str[len(self.text_cmd):].strip()
            if not keyword:
                yield event.plain_result(f"请带上要搜的名字哦，比如：{self.text_cmd} 催眠手机")
                return
            yield event.plain_result("正在检索...")
            
            success, msg = await asyncio.to_thread(self.search_jm, keyword)
            if success:
                album_id, album_title, authors, ratio = msg
                download_tip = f"\n\n💡 提示：引用本条消息并发送「{self.download_cmd}」就可以下载哦。" if self.enable_download else ""
                final_output = f"🎯匹配成功！\nJM号： {album_id}\n作品名：{album_title}\n作者： {authors}\n\n⚠️注意：文字检索可能存在误差。{download_tip}"
                yield event.plain_result(final_output)
            else: 
                yield event.plain_result(f"💔 尝试搜索「{keyword}」，但是 {msg}")
            return

        if not is_img_cmd: return
        raw_msg = event.message_obj.raw_message.get("message", [])
        segs = json.loads(raw_msg) if isinstance(raw_msg, str) else raw_msg
        reply_id = next((x.get("data", {}).get("id") for x in segs if isinstance(x, dict) and x.get("type") == "reply"), None)
        if not reply_id: return
        try:
            msg_data = await event.bot.call_action("get_msg", message_id=int(reply_id))
            img_data = None
            def walk_img(obj):
                nonlocal img_data
                if img_data: return
                if isinstance(obj, dict):
                    if obj.get("type") == "image": img_data = obj.get("data", {}); return
                    for v in obj.values(): walk_img(v)
                elif isinstance(obj, list):
                    for it in obj: walk_img(it)
            walk_img(msg_data)
            if not img_data: 
                yield event.plain_result("引用的消息没有图片呢。")
                return
            img_bytes = None
            url = img_data.get("url")
            file_name = img_data.get("file")
            yield event.plain_result("正在检索...")
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as session:
                if url and str(url).startswith("http"):
                    try:
                        async with session.get(url, headers={"User-Agent": self.ua}) as resp:
                            if resp.status == 200: img_bytes = await resp.read()
                    except Exception: pass
                if not img_bytes and file_name:
                    if file_name.startswith("base64://"): img_bytes = base64.b64decode(file_name.replace("base64://", ""))
                    elif os.path.exists(file_name):
                        with open(file_name, "rb") as f: img_bytes = f.read()
                if not img_bytes: 
                    yield event.plain_result("❌ 无法读取图片数据。")
                    return
            data, search_error = await self._soutubot_search(img_bytes)
            if search_error:
                logger.warning(f"【小祥找本】识图失败: {search_error}")
                yield event.plain_result("❌ 识图服务器暂时不可用，已自动重试仍失败，请稍后再试。")
                return
            data_list = data.get("data", []) or data.get("results", [])
            if not data_list: 
                yield event.plain_result("❌ 没有搜到相似的图呢。")
                return
            
            data_list.sort(key=self.get_similarity, reverse=True)
            
            highest_score = self.get_similarity(data_list[0]) if data_list else 0
            if highest_score < 50:
                yield event.plain_result(f"💔 Soutubot 未找到高置信度结果（最高相似度仅 {int(highest_score)}%），已自动拦截。\n如果你确定有这本，请尝试手动发送：小祥搜本 关键词")
                return

            all_jp_zh_words = []
            all_en_words = []
            debug_titles = []
            
            for item_idx, best_item in enumerate(data_list[:3]):
                score = self.get_similarity(best_item)
                if score < 50: continue
                
                raw_strings = []
                self.extract_all_texts(best_item, raw_strings)
                
                if not raw_strings:
                    debug_titles.append("【无有效字符串】")
                    continue
                    
                debug_titles.append(f"捕获词：{raw_strings[0][:20]}...")

                candidates = self.extract_candidates(raw_strings)

                for kw in candidates:
                    if re.search(r'[\u3040-\u30ff\u4e00-\u9fff]', kw):
                        if (score, kw) not in all_jp_zh_words:
                            all_jp_zh_words.append((score, kw))
                    else:
                        if (score, kw) not in all_en_words:
                            all_en_words.append((score, kw))
                            
            all_jp_zh_words.sort(key=lambda x: x[0], reverse=True)
            all_en_words.sort(key=lambda x: x[0], reverse=True)

            found = False
            tried_info = []
            
            for score, kw in all_jp_zh_words:
                success, msg = await asyncio.to_thread(self.search_jm, kw)
                if success:
                    album_id, album_title, authors, jm_ratio = msg
                    download_tip = f"\n\n💡 提示：引用本条消息并发送「{self.download_cmd}」就可以下载哦。" if self.enable_download else ""
                    low_conf_warn = "⚠️注意：识图相似度较低，请自行核对。" if score < 75 else "⚠️注意：识图可能存在误差，请自行核对。"
                    final_output = (
                        f"🎯匹配成功！\n"
                        f"JM号： {album_id}\n"
                        f"作品名：{album_title}\n"
                        f"作者： {authors}\n\n"
                        f"🔍 识图匹配：{int(score)}%\n"
                        f"🔍 命中词：{kw}\n"
                        f"{low_conf_warn}"
                        f"{download_tip}"
                    )
                    yield event.plain_result(final_output)
                    found = True
                    break
                else: 
                    tried_info.append(kw)
                    
            if not found:
                for score, kw in all_en_words:
                    success, msg = await asyncio.to_thread(self.search_jm, kw)
                    if success:
                        album_id, album_title, authors, jm_ratio = msg
                        download_tip = f"\n\n💡 提示：引用本条消息并发送「{self.download_cmd}」就可以下载哦。" if self.enable_download else ""
                        low_conf_warn = "⚠️注意：识图相似度较低，请自行核对。" if score < 75 else "⚠️注意：识图可能存在误差，请自行核对。"
                        final_output = (
                            f"🎯匹配成功！\n"
                            f"JM号： {album_id}\n"
                            f"作品名：{album_title}\n"
                            f"作者： {authors}\n\n"
                            f"🔍 识图匹配：{int(score)}%\n"
                            f"🔍 命中词：{kw}\n"
                            f"{low_conf_warn}"
                            f"{download_tip}"
                        )
                        yield event.plain_result(final_output)
                        found = True
                        break
                    else: 
                        tried_info.append(kw)
                    
            if not found:
                info_str = "\n".join(debug_titles[:3]) if debug_titles else "无"
                yield event.plain_result(
                    f"💔 Soutubot 找出的高置信度结果在 JM 中未通过校验。\n"
                    f"提取词：{info_str}\n"
                    f"已尝试词：{', '.join(tried_info[:5])} 等...\n"
                    f"如果你确定这是你要的本子，请尝试手动发送：小祥搜本 关键词"
                )
                
        except Exception as e:
            logger.error(f"报错: {traceback.format_exc()}")
            yield event.plain_result(f"❌ 主流程出错啦：{e}")
