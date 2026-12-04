"""Retired plaintext backup entry points.

Normal backup creation is exclusively via backup_sender.run_backup_job.
Keep this module for the old import and the existing process timezone.
Never create a raw SQL dump or archive credentials.
"""
import os
import time

def initialize_legacy_timezone():
    os.environ["TZ"]="Europe/Moscow"
    if hasattr(time,"tzset"):
        time.tzset()

initialize_legacy_timezone()

class BackupManager:
    def create_full_backup(self):
        return {"success":False,"error":"Используйте зашифрованное резервное копирование."}

    def create_full_project_backup(self):
        return self.create_full_backup()

    def get_backup_list(self):
        from backup_sender import secure_archives
        from datetime import datetime
        from zoneinfo import ZoneInfo
        result=[]
        for path in secure_archives():
            try:
                info=path.stat()
            except FileNotFoundError:
                continue
            result.append({"timestamp":path.stem,"file":path.name,"size":info.st_size,
                           "datetime":datetime.fromtimestamp(info.st_mtime,ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d %H:%M:%S"),
                           "type":"encrypted"})
        return result

backup_manager=BackupManager()
