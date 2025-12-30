import asyncio
import os
import logging
import tempfile
import re
import subprocess
import math
from typing import Dict, List, Optional

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters
)
import yt_dlp

# Настройка логирования
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# КОНСТАНТЫ
MAX_SINGLE_FILE_SIZE_MB = 45  # Разделяем по 45MB (49MB лимит)


class VideoDownloaderBot:
    def __init__(self, token: str):
        self.token = token
        self.user_states: Dict[int, Dict] = {}

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Обработчик команды /start"""
        user = update.effective_user

        welcome_text = (
            f"Привет, {user.first_name}!\n\n"
            "🎬 Я бот для скачивания видео с различных платформ.\n\n"
            "📹 Поддерживаемые платформы:\n"
            "• YouTube, VK, Rutube, Instagram\n"
            "• И многие другие\n\n"
            "⚡ Просто отправьте ссылку на видео\n"
            "Бот автоматически обработает его и отправит вам!"
        )

        await update.message.reply_text(welcome_text)

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Обработчик команды /help"""
        help_text = (
            "❓ Как пользоваться ботом:\n\n"
            "1. Отправьте ссылку на видео\n"
            "2. Выберите качество из списка\n"
            "3. Получите готовое видео\n\n"
            "💡 Особенности:\n"
            "• Автоматическое разделение больших видео\n"
            "• Поддержка высокого качества\n"
            "• Быстрая загрузка\n\n"
            "⚠️ Ограничения:\n"
            "• Telegram принимает файлы до 49MB\n"
            "• Большие видео разделяются на части\n\n"
            "🚀 Отправьте ссылку, чтобы начать!"
        )

        await update.message.reply_text(help_text)

    async def handle_video_url(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Обработка полученной ссылки на видео"""
        url = update.message.text.strip()
        user_id = update.effective_user.id

        if not url.startswith(('http://', 'https://')):
            await update.message.reply_text("❌ Пожалуйста, отправьте корректную ссылку.")
            return

        processing_msg = await update.message.reply_text("🔍 Анализирую видео...")

        try:
            # Получаем информацию о видео
            video_info = await self._get_video_info(url)
            if not video_info:
                await processing_msg.edit_text("❌ Не удалось получить информацию о видео.")
                return

            formats = self._extract_unique_formats(video_info)
            if not formats:
                await processing_msg.edit_text("❌ Не найдено подходящих форматов.")
                return

            # Сохраняем информацию
            self.user_states[user_id] = {
                'url': url,
                'formats': formats,
                'video_info': video_info,
                'chat_id': update.message.chat_id
            }

            # Создаем клавиатуру с выбором качества
            keyboard = self._create_quality_keyboard(formats)

            title = video_info.get('title', 'Неизвестно')[:50]

            await processing_msg.edit_text(
                f"✅ Найдено: {title}\n\nВыберите качество:",
                reply_markup=keyboard
            )

        except Exception as e:
            logger.error(f"Error: {e}")
            await processing_msg.edit_text("❌ Ошибка при анализе видео.")

    async def handle_quality_selection(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Обработка выбора качества"""
        query = update.callback_query
        await query.answer()

        user_id = update.effective_user.id
        data = query.data

        if user_id not in self.user_states:
            await query.edit_message_text("❌ Сессия устарела.")
            return

        user_data = self.user_states[user_id]

        if data == 'cancel':
            await query.edit_message_text("❌ Отменено.")
            del self.user_states[user_id]
            return

        # Получаем выбранный формат
        format_id = data.split('_')[1]
        selected_format = None

        for fmt in user_data['formats']:
            if str(fmt.get('format_id')) == format_id:
                selected_format = fmt
                break

        if not selected_format:
            await query.edit_message_text("❌ Качество недоступно.")
            del self.user_states[user_id]
            return

        resolution = selected_format.get('resolution', 'N/A')
        await query.edit_message_text(f"⏬ Скачиваю {resolution}...")

        try:
            # Скачиваем видео
            video_path = await self._download_video(user_data['url'], format_id)
            if not video_path or not os.path.exists(video_path):
                raise Exception("Ошибка скачивания")

            original_size_mb = os.path.getsize(video_path) / 1024 / 1024

            # Если видео меньше лимита - отправляем как есть
            if original_size_mb <= MAX_SINGLE_FILE_SIZE_MB:
                await self._send_single_video(
                    query, video_path,
                    user_data['video_info'].get('title', 'video'),
                    selected_format
                )
            else:
                # Разделяем на части
                await self._split_and_send_video(
                    query, video_path,
                    user_data['video_info'].get('title', 'video'),
                    original_size_mb
                )

            # Удаляем временный файл
            if os.path.exists(video_path):
                os.unlink(video_path)

            # Очищаем состояние
            del self.user_states[user_id]

        except Exception as e:
            logger.error(f"Error: {e}")
            await query.edit_message_text(f"❌ Ошибка: {str(e)[:80]}")
            if user_id in self.user_states:
                del self.user_states[user_id]

    async def _send_single_video(self, query, video_path: str, title: str, format_info: Dict):
        """Отправка одного видео файла"""
        try:
            caption = f"✅ {title[:80]}\n️ {format_info.get('resolution', 'N/A')}"

            with open(video_path, 'rb') as video_file:
                await query.message.reply_video(
                    video=video_file,
                    caption=caption,
                    supports_streaming=True,
                    filename=f"{title[:30]}.mp4",
                    read_timeout=300,
                    write_timeout=300,
                )

            await query.edit_message_text("✅ Готово!")

        except Exception as e:
            logger.error(f"Send error: {e}")
            raise Exception("Не удалось отправить видео")

    async def _split_and_send_video(self, query, video_path: str, title: str,
                                    total_size_mb: float):
        """Разделяет видео на части и отправляет их"""
        # Рассчитываем количество частей
        parts_needed = math.ceil(total_size_mb / MAX_SINGLE_FILE_SIZE_MB)

        await query.edit_message_text(f"📦 Разделяю на {parts_needed} частей...")

        try:
            # Разделяем видео на части
            video_parts = await self._split_video_by_duration(video_path, parts_needed)

            if not video_parts:
                raise Exception("Не удалось разделить видео")

            # Отправляем все части
            for i, part_path in enumerate(video_parts, 1):
                part_caption = f"📹 {title[:60]}\n📋 Часть {i}/{len(video_parts)}"

                with open(part_path, 'rb') as part_file:
                    await query.message.reply_video(
                        video=part_file,
                        caption=part_caption,
                        supports_streaming=True,
                        filename=f"{title[:20]}_part{i}.mp4",
                        read_timeout=300,
                        write_timeout=300,
                    )

                # Удаляем временный файл части
                os.unlink(part_path)

                if i < len(video_parts):
                    await query.edit_message_text(f"📤 Отправлена часть {i}/{len(video_parts)}")
                else:
                    await query.edit_message_text(f"✅ Все {len(video_parts)} частей отправлены!")

        except Exception as e:
            logger.error(f"Split error: {e}")
            raise Exception("Ошибка при разделении видео")

    async def _split_video_by_duration(self, video_path: str, parts: int) -> List[str]:
        """Разделяет видео на части по длительности"""
        try:
            # Получаем длительность видео
            duration = await self._get_video_duration(video_path)
            if not duration or duration == 0:
                duration = 60

            duration_per_part = duration / parts
            parts_list = []

            for i in range(parts):
                start_time = i * duration_per_part
                output_path = os.path.join(
                    tempfile.gettempdir(),
                    f"part_{i + 1}_{os.path.basename(video_path)}"
                )

                # Команда ffmpeg для вырезания части
                cmd = [
                    'ffmpeg',
                    '-i', video_path,
                    '-ss', str(start_time),
                    '-t', str(duration_per_part),
                    '-c', 'copy',
                    '-avoid_negative_ts', 'make_zero',
                    output_path,
                    '-y'
                ]

                result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)

                if result.returncode == 0 and os.path.exists(output_path):
                    parts_list.append(output_path)

            return parts_list

        except Exception as e:
            logger.error(f"Split error: {e}")
            return []

    async def _get_video_duration(self, video_path: str) -> float:
        """Получает длительность видео"""
        try:
            cmd = [
                'ffprobe',
                '-v', 'error',
                '-show_entries', 'format=duration',
                '-of', 'default=noprint_wrappers=1:nokey=1',
                video_path
            ]

            result = subprocess.run(cmd, capture_output=True, text=True)
            return float(result.stdout.strip())
        except:
            return 0

    async def _download_video(self, url: str, format_id: str) -> Optional[str]:
        """Асинхронная загрузка видео"""
        loop = asyncio.get_event_loop()

        # Создаем временную папку
        temp_dir = tempfile.mkdtemp()
        output_template = os.path.join(temp_dir, 'video.%(ext)s')

        ydl_opts = {
            'format': format_id,
            'outtmpl': output_template,
            'quiet': True,
            'no_warnings': True,
            'merge_output_format': 'mp4',
        }

        def sync_download():
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])
                    # Ищем скачанный файл
                    for ext in ['mp4', 'webm', 'mkv']:
                        possible_file = os.path.join(temp_dir, f'video.{ext}')
                        if os.path.exists(possible_file):
                            return possible_file
            except Exception:
                return None

        return await loop.run_in_executor(None, sync_download)

    def _extract_unique_formats(self, video_info: Dict) -> List[Dict]:
        """Извлекает уникальные форматы"""
        formats_dict = {}

        for fmt in video_info.get('formats', []):
            if fmt.get('vcodec') != 'none':
                resolution = self._get_resolution(fmt)
                has_audio = fmt.get('acodec') != 'none'

                key = f"{resolution}_{has_audio}"

                if key not in formats_dict:
                    formats_dict[key] = {
                        'format_id': fmt.get('format_id'),
                        'resolution': resolution,
                        'has_audio': has_audio,
                    }

        # Сортируем по качеству
        formats_list = list(formats_dict.values())
        formats_list.sort(key=lambda x: self._parse_resolution(x['resolution']), reverse=True)

        return formats_list[:6]

    def _create_quality_keyboard(self, formats: List[Dict]) -> InlineKeyboardMarkup:
        """Создание клавиатуры с выбором качества"""
        keyboard = []

        # Иконки для разных качеств
        quality_icons = {
            '2160': '🎬', '1440': '🎬', '1080': '🎥',
            '720': '📹', '480': '📽️', '360': '🎞️', '144': '📱'
        }

        for fmt in formats:
            resolution = fmt.get('resolution', 'N/A')
            has_audio = fmt.get('has_audio', False)

            # Получаем основное качество
            main_quality = self._get_main_quality(resolution)
            icon = quality_icons.get(main_quality, '🎬')

            # Формируем текст кнопки
            audio_text = " 🔊" if has_audio else ""

            if self._parse_resolution(resolution) >= 720:
                quality_mark = " (HD)"
            else:
                quality_mark = ""

            button_text = f"{icon} {resolution}{quality_mark}{audio_text}"

            keyboard.append([
                InlineKeyboardButton(
                    button_text[:30],
                    callback_data=f"format_{fmt['format_id']}"
                )
            ])

        keyboard.append([InlineKeyboardButton("❌ Отмена", callback_data="cancel")])

        return InlineKeyboardMarkup(keyboard)

    def _get_resolution(self, fmt: Dict) -> str:
        """Получение строки разрешения"""
        height = fmt.get('height')
        if height:
            return f"{height}p"
        elif fmt.get('resolution'):
            res = fmt.get('resolution', '')
            if 'x' in res:
                try:
                    return f"{int(res.split('x')[1])}p"
                except:
                    return res
            return res
        else:
            return 'N/A'

    def _get_main_quality(self, resolution: str) -> str:
        """Определяет основное качество"""
        try:
            if 'p' in resolution:
                height = int(re.search(r'(\d+)p', resolution).group(1))
                if height >= 1080:
                    return '1080'
                elif height >= 720:
                    return '720'
                elif height >= 480:
                    return '480'
                else:
                    return '360'
            return resolution
        except:
            return resolution

    def _parse_resolution(self, resolution: str) -> int:
        """Парсинг разрешения"""
        try:
            if 'p' in resolution:
                return int(re.search(r'(\d+)p', resolution).group(1))
            elif 'x' in resolution:
                return int(resolution.split('x')[1])
            else:
                return 0
        except:
            return 0

    async def _get_video_info(self, url: str) -> Optional[Dict]:
        """Получение информации о видео"""
        loop = asyncio.get_event_loop()

        def sync_extract():
            with yt_dlp.YoutubeDL({'quiet': True}) as ydl:
                return ydl.extract_info(url, download=False)

        try:
            return await loop.run_in_executor(None, sync_extract)
        except:
            return None

    def run(self):
        """Запуск бота"""
        application = Application.builder().token(self.token).build()

        application.add_handler(CommandHandler("start", self.start))
        application.add_handler(CommandHandler("help", self.help_command))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_video_url))
        application.add_handler(CallbackQueryHandler(self.handle_quality_selection))

        logger.info("Бот запущен...")
        application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


def main():
    """Основная функция"""
    BOT_TOKEN = "YOUR_BOT_TOKEN"

    if not BOT_TOKEN:
        print("❌ Укажите токен бота")
        return

    bot = VideoDownloaderBot(BOT_TOKEN)
    bot.run()


if __name__ == '__main__':
    main()
