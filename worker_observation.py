"""Detect stopped background tasks and stalled critical cycles; never restart them."""
import time

LABELS={
    "fiscal":"Чеки и возвраты","access":"Доступ после оплаты",
    "payment_alerts":"Платёжные уведомления","purchase_notices":"Уведомления о покупке",
    "tariff_prices":"Расписание тарифов","monitor_delivery":"Доставка системных уведомлений",
    "renewal":"Автопродление","lifecycle":"Синхронизация ключей",
    "archive":"Архивирование ключей","referral_delivery":"Реферальные уведомления",
    "referral_application":"Реферальные начисления",
    "financial_daily":"Ежедневная финансовая сверка",
}
CRITICAL={"fiscal":600,"access":600}


class Workers:
    def __init__(self,clock=time.monotonic):
        self.clock=clock
        self.started=clock()
        self.tasks={}
        self.completed={}

    def attach(self,name,task):
        if name not in LABELS or name in self.tasks:
            raise ValueError("Invalid worker registration")
        self.tasks[name]=task

    def success(self,name):
        if name in CRITICAL:
            self.completed[name]=self.clock()

    def observe(self):
        now=self.clock()
        result={}
        for name,task in self.tasks.items():
            value="Задача выполняется"
            if task.done():
                value="Задача остановлена"
            elif name in CRITICAL:
                stamp=self.completed.get(name)
                age=now-(stamp if stamp is not None else self.started)
                if age<0:
                    value="Нет данных"
                elif age>CRITICAL[name]:
                    value="Цикл не завершён"
                elif stamp is None:
                    value="Ожидается первый цикл"
                else:
                    value="Цикл завершён"
            result["opsworker:"+name]=(LABELS[name],value)
        return result
