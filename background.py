"""Keep slow integrations out of Telegram's sequential update queue."""
import asyncio
import logging

log=logging.getLogger('cincin')

class BackgroundChecks:
    def __init__(self):self.tasks={}

    def running(self,uid):
        task=self.tasks.get(uid)
        return task is not None and not task.done()

    async def launch(self,uid,application,message,operation):
        if self.running(uid):
            await message.reply_text('⏳ Предыдущая проверка ещё выполняется. Меню и поддержка доступны; повторно запускать проверку не нужно.')
            return False
        await message.reply_text('⏳ Проверяю данные. Это может занять до нескольких минут. Результат придёт отдельным сообщением, меню остаётся доступным.')
        async def work():
            try:await operation()
            except asyncio.CancelledError:raise
            except Exception as error:
                log.warning('Background check failed: %s',type(error).__name__)
                text=str(error) if isinstance(error,ValueError) else 'Не удалось завершить проверку. Попробуйте позже или напишите в поддержку.'
                try:await message.reply_text(text)
                except Exception:log.warning('Could not deliver background error')
            finally:
                if self.tasks.get(uid) is asyncio.current_task():self.tasks.pop(uid,None)
        self.tasks[uid]=application.create_task(work())
        return True
