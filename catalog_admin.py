"""Catalog changes shared by the Telegram and web administrators."""
from contextlib import closing
import sqlite3
from pathlib import Path
from contextlib import contextmanager

from balance_ledger import kopecks, MAX_KOPECKS
from manual_key_terms import is_admin_tariff, parse_term
import tariff_visibility as visibility

TARIFF_COLUMNS = "id,name,price_rub,duration_days,traffic_gb,ip_limit,is_active"


class CatalogConflict(ValueError):
    """The form was opened before another catalog change."""


@contextmanager
def catalog_transaction(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw", uri=True, timeout=15)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        yield db


def _display_tariff(db, row):
    if row is None:
        return None
    mode, active = visibility.state(db, row[0], row[6])
    if is_admin_tariff(row[1]):
        mode = "manual"
    return (*row[:6], active, mode)


def tariff_rows(db, *, editable=False, active_only=False, include_visibility=False):
    conditions=[]
    if editable:
        conditions.append("lower(trim(name))!='admin tariff'")
    if active_only:
        conditions.append("is_active=1")
    where=" WHERE "+" AND ".join(conditions) if conditions else ""
    rows=db.execute("SELECT "+TARIFF_COLUMNS+" FROM tariffs"+where+" ORDER BY id").fetchall()
    if include_visibility:
        return [_display_tariff(db, row) for row in rows]
    if editable:
        # Legacy Telegram tariff editor cannot change scoped tariffs.
        rows=[row for row in rows if visibility.special(db, row[0]) is None]
    return rows


@contextmanager
def catalog_read(path):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        db.execute("BEGIN")
        yield db


def list_tariffs(path, *, editable=False, active_only=False, include_visibility=False):
    with catalog_read(path) as db:
        return tariff_rows(db,editable=editable,active_only=active_only,include_visibility=include_visibility)


def tariff_snapshot(path, tariff_id, *, include_visibility=False):
    with catalog_read(path) as db:
        row=db.execute("SELECT "+TARIFF_COLUMNS+" FROM tariffs WHERE id=?",(tariff_id,)).fetchone()
        return _display_tariff(db,row) if include_visibility else row


def tariff_overview(path):
    from tariff_schedule import overview
    with catalog_read(path) as db:
        rows=tariff_rows(db,include_visibility=True)
        return rows,*overview(db)


def tariff_field(field, value):
    """Same field rules for the Telegram form and catalog writes."""
    if field=="name":
        if not isinstance(value,str) or not value.strip():
            raise ValueError("Укажите название тарифа.")
        value=value.strip()
        if is_admin_tariff(value):
            raise ValueError("Admin Tariff предназначен только для ручной выдачи.")
        return value
    if field=="price":
        try:
            if isinstance(value,str):
                value=value.strip().replace(",",".")
            return kopecks(value,maximum=MAX_KOPECKS)/100
        except ValueError:
            raise ValueError("Укажите цену от 0 до 100 000 ₽ с точностью до копейки.") from None
    if field not in ("days","traffic","ip"):
        raise ValueError("Неизвестное поле тарифа.")
    try:
        value=parse_term(value,None,field)
        if field=="days" and value<1:
            raise ValueError("Days must be positive")
        return value
    except ValueError:
        raise ValueError("Проверьте срок действия, трафик и лимит IP тарифа.") from None


def tariff_values(name, price, days, traffic, ip):
    return tuple(tariff_field(field,value) for field,value in
                 zip(("name","price","days","traffic","ip"),(name,price,days,traffic,ip)))


def create_tariff(path, name, price, days, traffic, ip, *, scope="public", device_limit=None):
    values = tariff_values(name, price, days, traffic, ip)
    visibility.validate(scope,values[1])
    with catalog_transaction(path) as db:
        tariff_id=db.execute("""INSERT INTO tariffs(name,price_rub,duration_days,traffic_gb,ip_limit,is_active)
            VALUES(?,?,?,?,?,?)""", (*values,int(scope=="public"))).lastrowid
        if scope!="public":
            visibility.save_special(db,tariff_id,scope,True)
        if device_limit is not None:
            from tariff_device_limits import put
            put(db,tariff_id,device_limit)
        return tariff_id


def update_tariff(path, tariff_id, name, price, days, traffic, ip, *, expected, is_active=None, scope=None, device_limit=None, expected_device_limit=None):
    if type(tariff_id) is not int or tariff_id <= 0 or not isinstance(expected, (list, tuple)) or len(expected) not in (7,8):
        raise CatalogConflict("Откройте тариф заново.")
    if type(expected[0]) is not int or expected[0] != tariff_id:
        raise CatalogConflict("Откройте тариф заново.")
    if is_active is not None and type(is_active) is not bool:
        raise ValueError("Некорректный статус тарифа.")
    values = tariff_values(name, price, days, traffic, ip)
    with catalog_transaction(path) as db:
        row = db.execute("SELECT " + TARIFF_COLUMNS + " FROM tariffs WHERE id=?", (tariff_id,)).fetchone()
        if row is None or tuple(expected) != tuple(_display_tariff(db,row) if len(expected)==8 else row):
            raise CatalogConflict("Тариф изменён или удалён в другом сеансе. Откройте его заново.")
        if is_admin_tariff(row[1]):
            raise ValueError("Admin Tariff предназначен только для ручной выдачи.")
        old_scope, old_active = visibility.state(db,tariff_id,row[6])
        if len(expected)==7 and (old_scope!="public" or scope is not None):
            raise CatalogConflict("Настройте доступность тарифа в веб-админке.")
        if device_limit is not None:
            from tariff_device_limits import get,put,validate
            if validate(expected_device_limit)!=get(db,tariff_id,manual=old_scope=="manual"):
                raise CatalogConflict("Лимит устройств изменён. Откройте тариф заново.")
            put(db,tariff_id,device_limit)
        scope=old_scope if scope is None else scope
        visibility.validate(scope,values[1])
        visibility.check_scope_change(db,tariff_id,old_scope,scope)
        active = old_active if is_active is None else int(is_active)
        if scope=="public" and old_scope!="public":
            visibility.clear_special(db,tariff_id)
        db.execute("""UPDATE tariffs SET name=?,price_rub=?,duration_days=?,traffic_gb=?,ip_limit=?,is_active=?
            WHERE id=?""", (*values,active if scope=="public" else 0,tariff_id))
        if scope!="public":
            visibility.save_special(db,tariff_id,scope,active)
        return (*values,active)


def archive_tariff(path, tariff_id):
    with catalog_transaction(path) as db:
        row = db.execute("""UPDATE tariffs SET is_active=0 WHERE id=?
            AND lower(trim(name))!='admin tariff'""", (tariff_id,))
        if not row.rowcount:
            raise ValueError("Тариф отсутствует или предназначен для ручной выдачи.")
        visibility.deactivate(db,tariff_id)


SERVER_REFERENCES = ("subscriptions", "server_assignments", "subscription_inbound_memberships",
    "vpn4us_issue_journal", "vpn4us_sync_journal", "orphan_key_removals", "admin_key_removals",
    "admin_key_edits", "expired_key_archives", "auto_renewal_operations", "referral_redemptions",
    "lifecycle_sync_edits")


def server_has_references(db, server_id):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return any(db.execute(f"SELECT 1 FROM {table} WHERE server_id=? LIMIT 1", (server_id,)).fetchone()
               for table in SERVER_REFERENCES if table in tables)


def server_name_value(name):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
        raise ValueError("Укажите название сервера (до 120 символов).")
    return name.strip()


def panel_url_value(value):
    from dashboard_metrics import panel_url_allowed
    if not isinstance(value,str):
        raise ValueError("Укажите URL панели.")
    value=value.strip()
    if len(value)>2048 or "?" in value or "#" in value or not panel_url_allowed(value):
        raise ValueError("Введите HTTPS URL панели (HTTP только для 127.0.0.1 или ::1), без учётных данных, параметров и фрагмента.")
    return value.rstrip("/")


def server_token_value(token):
    if not isinstance(token, str):
        raise ValueError("Некорректный API-токен.")
    token=token.strip()
    if token.lower().startswith("bearer "):
        token=token[7:].strip()
    if (not token or token.lower()=="bearer" or len(token)>4096 or
            any(ord(c)<33 or ord(c)>126 for c in token)):
        raise ValueError("Некорректный API-токен.")
    return token


def subscription_base_value(value):
    from subscription_links import validate_subscription_base
    if not isinstance(value,str) or len(value)>2048:
        raise ValueError("Некорректный URL подписки.")
    return validate_subscription_base(value) if value.strip() else ""


def _unique_server(db,url,exclude=0):
    if db.execute("SELECT 1 FROM servers WHERE rtrim(trim(url),'/')=? AND id!=?",(url,exclude)).fetchone():
        raise ValueError("Сервер с таким URL уже есть. Изменения не сохранены.")


def _encrypt_server_token(path, token, encode):
    if encode is None:
        from encryption import EncryptionManager
        encode=EncryptionManager(path).encrypt
    try:
        result=encode(token)
        if not isinstance(result,str) or not result or result==token:
            raise ValueError
        return result
    except Exception:
        raise RuntimeError("Не удалось зашифровать API-токен.") from None


def create_server(path,name,url,token,sub_url="",*,encode=None):
    name,url,token,sub_url=(server_name_value(name),panel_url_value(url),server_token_value(token),
                            subscription_base_value(sub_url))
    # Encryption initialization may open its own transaction. Do not nest it.
    encoded=_encrypt_server_token(path,token,encode)
    with catalog_transaction(path) as db:
        _unique_server(db,url)
        return db.execute("""INSERT INTO servers(name,url,api_token,is_active,status,sub_url)
            VALUES(?,?,?,1,'pending',?)""",(name,url,encoded,sub_url)).lastrowid


def server_revision(row, secret):
    import hmac
    import json
    return hmac.digest(secret,json.dumps(tuple(row),ensure_ascii=False).encode(),"sha256").hex()


def server_identity(path, server_id):
    """Only public admin metadata; never select the panel token."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        row=db.execute("SELECT id,name FROM servers WHERE id=?",(server_id,)).fetchone()
    if row is None:
        raise CatalogConflict("Сервер не найден.")
    return dict(zip(("id","name"),row))


def edit_server_snapshot(path,server_id,secret):
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as db:
        row=db.execute("SELECT id,name,url,sub_url,api_token,is_active FROM servers WHERE id=?",(server_id,)).fetchone()
    if not row:
        raise CatalogConflict("Сервер не найден.")
    return dict(zip(("id","name","url","sub_url"),row[:4])),server_revision(row,secret)


def update_server(path,server_id,name,url,token,sub_url,*,expected,secret,encode=None):
    import hmac
    name,url,sub_url=server_name_value(name),panel_url_value(url),subscription_base_value(sub_url)
    encoded=_encrypt_server_token(path,server_token_value(token),encode) if token.strip() else None
    with catalog_transaction(path) as db:
        row=db.execute("SELECT id,name,url,sub_url,api_token,is_active FROM servers WHERE id=?",(server_id,)).fetchone()
        if not row or not isinstance(expected,str) or not hmac.compare_digest(server_revision(row,secret),expected):
            raise CatalogConflict("Настройки сервера изменились. Откройте редактор заново.")
        _unique_server(db,url,server_id)
        if url!=row[2].rstrip("/") and server_has_references(db,server_id):
            raise ValueError("С сервером связаны ключи или операции. Смена адреса требует отдельной миграции.")
        db.execute("""UPDATE servers SET name=?,url=?,sub_url=?,api_token=?,status='unknown' WHERE id=?""",
                   (name,url,sub_url,encoded if encoded is not None else row[4],server_id))


def remove_server(path, server_id):
    with catalog_transaction(path) as db:
        if server_has_references(db,server_id):
            raise ValueError("С сервером связаны ключи или операции. Удаление недоступно.")
        try:
            removed = db.execute("DELETE FROM servers WHERE id=?", (server_id,))
        except sqlite3.IntegrityError as exc:
            raise ValueError("Сервер используется другими записями. Удаление недоступно.") from exc
        if not removed.rowcount:
            raise ValueError("Сервер уже удалён.")
