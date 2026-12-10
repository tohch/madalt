#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ALT Диагност — первый локальный модуль сбора и анализа (только чтение).
Совместимость: Python 3.8+, стандартная библиотека.
"""

import argparse
import datetime as dt
import html
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

APP_NAME = "ALT Диагност"
APP_VERSION = "0.1.1"
BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REPORT_DIR = BASE_DIR / "reports"

# Начальный набор правил. Правила намеренно консервативные:
# совпадение означает повод проверить проблему, а не доказанный диагноз.
RULES = [
    {
        "id": "STORAGE-001", "category": "Диски и файловая система", "severity": "critical",
        "title": "Возможна нехватка места на файловой системе",
        "patterns": [r"no space left on device", r"ошибк.{0,20}нет места", r"disk quota exceeded"],
        "recommendation": "Проверьте заполнение разделов командой df -h. Не удаляйте системные файлы без выяснения причины.",
    },
    {
        "id": "STORAGE-002", "category": "Диски и файловая система", "severity": "critical",
        "title": "Обнаружены сообщения об ошибках ввода-вывода диска",
        "patterns": [r"i/o error", r"blk_update_request.*error", r"buffer i/o error", r"ata\d+.*error"],
        "recommendation": "Сделайте резервную копию важных данных. Проверьте SMART накопителя и кабели/подключение. Не запускайте исправление файловой системы до резервного копирования.",
    },
    {
        "id": "PRINT-001", "category": "Печать", "severity": "warning",
        "title": "В журнале обнаружены ошибки подсистемы печати CUPS",
        "patterns": [r"cups\.service.*failed", r" cupsd\[.*\].*(error|failed)", r"printer.*(not found|unreachable|stopped)"],
        "recommendation": "Проверьте systemctl status cups и journalctl -u cups -b --no-pager. Затем проверьте доступность принтера и очередь печати.",
    },
    {
        "id": "NETWORK-001", "category": "Сеть", "severity": "warning",
        "title": "Возможна проблема разрешения DNS-имён",
        "patterns": [r"temporary failure in name resolution", r"could not resolve host", r"no servers could be reached"],
        "recommendation": "Проверьте сетевое подключение, настройки DNS и доступность шлюза. Само сообщение не доказывает неисправность DNS-сервера.",
    },
    {
        "id": "NETWORK-002", "category": "Сеть", "severity": "warning",
        "title": "Обнаружены сообщения о потере сетевого соединения",
        "patterns": [r"link is down", r"carrier lost", r"network is unreachable", r"no carrier"],
        "recommendation": "Проверьте состояние интерфейса, кабель, порт коммутатора и настройки сети. Для просмотра интерфейсов используйте ip -brief address.",
    },
    {
        "id": "PKG-001", "category": "Пакеты и обновления", "severity": "warning",
        "title": "В журнале обнаружены ошибки APT или RPM",
        "patterns": [r"unmet dependencies", r"dependency problems prevent configuration", r"rpmdb.*(error|corrupt)", r"apt-get.*(error|failed)"],
        "recommendation": "Сохраните полный текст ошибки. Проверьте состояние пакетной системы; не удаляйте пакеты и не запускайте массовое исправление зависимостей автоматически.",
    },
    {
        "id": "GRAPHICS-001", "category": "Графическая оболочка", "severity": "warning",
        "title": "Обнаружены ошибки графического сервера или дисплейного менеджера",
        "patterns": [r"xorg.*(fatal|error)", r"(lightdm|sddm|gdm)\.service.*failed", r"failed to start.*display manager"],
        "recommendation": "Проверьте журнал дисплейного менеджера и Xorg. Не меняйте драйвер видеокарты до сохранения журналов и уточнения модели оборудования.",
    },
    {
        "id": "INTEGRITY-001", "category": "Целостность и безопасность", "severity": "warning",
        "title": "Не удалось подтвердить успешное выполнение проверки целостности",
        # Ошибка выполнения проверки не равна обнаруженному изменению файлов.
        "patterns": [r"integalert.*(error|failed)", r"integrity check.*(failed|error|could not|unable)"],
        "recommendation": "Проверьте журнал службы командой journalctl -u integalert.service -b --no-pager. Пока не установлено, что проверка завершилась успешно, но это само по себе не доказывает изменение или повреждение системных файлов. Не запускайте автоматическое исправление до выяснения причины.",
    },
    {
        "id": "MEMORY-001", "category": "Память", "severity": "critical",
        "title": "В журнале обнаружены признаки нехватки памяти или работы OOM-killer",
        "patterns": [r"out of memory", r"oom-kill", r"killed process .* out of memory"],
        "recommendation": "Проверьте потребление памяти и процессы. Сопоставьте время события с зависанием приложений; не завершайте процессы автоматически.",
    },
]


def run_command(args, timeout=12):
    """Запускает только команды чтения; возвращает stdout/stderr и код."""
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, errors="replace", timeout=timeout,
                           check=False)
        return {"ok": p.returncode == 0, "returncode": p.returncode,
                "stdout": p.stdout.strip(), "stderr": p.stderr.strip()}
    except FileNotFoundError:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "Команда не найдена: {}".format(args[0])}
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "Превышено время ожидания команды"}
    except Exception as exc:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}


def read_os_release():
    data = {}
    for path in (Path("/etc/os-release"), Path("/etc/altlinux-release"), Path("/etc/altlinux_version")):
        try:
            if path.is_file():
                content = path.read_text(encoding="utf-8", errors="replace")
                if path.name == "os-release":
                    for line in content.splitlines():
                        if "=" in line and not line.lstrip().startswith("#"):
                            k, v = line.split("=", 1)
                            data[k] = v.strip().strip('"').strip("'")
                else:
                    data[path.name] = content.strip()
        except OSError:
            pass
    return data


def read_meminfo():
    result = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii", errors="replace").splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                result[key] = value.strip()
    except OSError:
        pass
    return result


def collect_disk_usage():
    rows = []
    result = run_command(["df", "-P", "-h"], timeout=8)
    if result["stdout"]:
        lines = result["stdout"].splitlines()
        for line in lines[1:]:
            parts = line.split()
            if len(parts) >= 6:
                rows.append({"filesystem": parts[0], "size": parts[1], "used": parts[2],
                             "available": parts[3], "use_percent": parts[4],
                             "mountpoint": " ".join(parts[5:])})
    return rows, result


def collect_failed_units():
    result = run_command(["systemctl", "--failed", "--no-legend", "--no-pager"], timeout=10)
    units = []
    if result["stdout"]:
        for line in result["stdout"].splitlines():
            if line.strip():
                units.append(line.strip())
    return units, result


def collect_journal(days=1, max_lines=1500):
    # Ограничиваем объём и период. Полный журнал на сервер не отправляется.
    since = "{} days ago".format(max(1, min(days, 30)))
    result = run_command(["journalctl", "--since", since, "-p", "warning..alert",
                          "-n", str(max_lines), "--no-pager", "-o", "short-iso"], timeout=35)
    if result["stdout"]:
        return result["stdout"], {"source": "journalctl", "accessible": True,
                                  "returncode": result["returncode"], "note": "Выбраны warning и более серьёзные приоритеты."}
    # Резервный вариант для систем, где журнал systemd недоступен.
    candidates = [Path("/var/log/messages"), Path("/var/log/syslog"), Path("/var/log/boot.log")]
    collected = []
    sources = []
    for path in candidates:
        try:
            if path.is_file() and os.access(str(path), os.R_OK):
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_lines:]
                collected.extend(lines)
                sources.append(str(path))
        except OSError:
            continue
    if collected:
        return "\n".join(collected), {"source": sources, "accessible": True,
                                     "returncode": None, "note": "Использованы доступные файлы /var/log."}
    return "", {"source": "journalctl и /var/log", "accessible": False,
                 "returncode": result["returncode"],
                 "note": "Журналы недоступны или пусты. Для полного сбора запустите модуль от администратора."}


def _failed_unit_names(failed_units):
    """Извлекает имена unit-файлов из строк systemctl --failed."""
    names = []
    for line in failed_units or []:
        match = re.search(r"([A-Za-z0-9_.@:-]+\.service)\s+loaded\s+failed", line)
        if not match:
            match = re.search(r"([A-Za-z0-9_.@:-]+\.service)", line)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


def analyze_text(log_text, failed_units):
    """Анализирует журнал и состояние служб, объединяя связанные признаки."""
    findings = []
    lower = (log_text or "").lower()
    failed_names = _failed_unit_names(failed_units)
    integrity_failed = any(name.startswith("integalert") for name in failed_names)

    # Статус failed оцениваем по выводу systemctl, а не по одной общей фразе в журнале.
    for rule in RULES:
        if rule["id"] == "INTEGRITY-001":
            continue
        # Не дублируем отказ CUPS/дисплейного менеджера отдельным правилом,
        # если эта же служба уже присутствует в подтверждённом списке failed.
        if rule["id"] == "PRINT-001" and any(name.startswith("cups") for name in failed_names):
            continue
        if rule["id"] == "GRAPHICS-001" and any(name in ("lightdm.service", "sddm.service", "gdm.service") for name in failed_names):
            continue
        matches = []
        for pattern in rule["patterns"]:
            try:
                if re.search(pattern, lower, flags=re.IGNORECASE):
                    matches.append(pattern)
            except re.error:
                continue
        if matches:
            findings.append({
                "rule_id": rule["id"], "category": rule["category"],
                "severity": rule["severity"], "title": rule["title"],
                "evidence_patterns": matches,
                "recommendation": rule["recommendation"],
                "confidence": "предварительное совпадение",
            })

    integrity_rule = next(rule for rule in RULES if rule["id"] == "INTEGRITY-001")
    integrity_patterns = []
    for pattern in integrity_rule["patterns"]:
        try:
            if re.search(pattern, lower, flags=re.IGNORECASE):
                integrity_patterns.append(pattern)
        except re.error:
            continue

    if integrity_failed or integrity_patterns:
        evidence = list(integrity_patterns)
        if integrity_failed:
            evidence.append("systemctl --failed: integalert.service")
        findings.append({
            "rule_id": "INTEGRITY-001",
            "related_rule_ids": ["SYSTEMD-001"] if integrity_failed else [],
            "category": "Целостность и безопасность",
            "severity": "warning",
            "title": "Не удалось подтвердить успешное выполнение проверки целостности",
            "affected_services": [name for name in failed_names if name.startswith("integalert")],
            "evidence_patterns": evidence,
            "recommendation": "Проверьте журнал службы командой journalctl -u integalert.service -b --no-pager. Ошибка запуска или выполнения проверки не доказывает, что системные файлы были изменены. Не запускайте автоматическое исправление до выяснения причины.",
            "confidence": "Сбой службы/проверки подтверждён; фактическое нарушение целостности не установлено.",
        })

    other_failed = [name for name in failed_names if not name.startswith("integalert")]
    if other_failed:
        findings.append({
            "rule_id": "SYSTEMD-001",
            "category": "Системные службы",
            "severity": "warning",
            "title": "Обнаружены службы в состоянии failed",
            "affected_services": other_failed,
            "evidence_patterns": ["systemctl --failed"],
            "recommendation": "Изучите журнал каждой указанной службы командой journalctl -u ИМЯ_СЛУЖБЫ -b --no-pager. Сам статус failed не определяет критичность: необходимо учитывать назначение службы и влияние на работу компьютера.",
            "confidence": "Состояние failed подтверждено выводом systemctl; влияние на работу системы требует оценки.",
        })
    return findings


def collect(days):
    started = dt.datetime.now().astimezone()
    os_info = read_os_release()
    disk_rows, disk_cmd = collect_disk_usage()
    failed_units, failed_cmd = collect_failed_units()
    journal_text, journal_meta = collect_journal(days=days)
    findings = analyze_text(journal_text, failed_units)
    mem = read_meminfo()
    report = {
        "application": APP_NAME,
        "application_version": APP_VERSION,
        "created_at": started.isoformat(timespec="seconds"),
        "computer": {
            "hostname": socket.gethostname(),
            "os": os_info,
            "kernel": platform.release(),
            "architecture": platform.machine(),
            "python": platform.python_version(),
            "uptime_seconds": None,
        },
        "resources": {"memory": mem, "disks": disk_rows},
        "services": {"failed_units": failed_units, "command": failed_cmd},
        "journal": {"metadata": journal_meta, "lines_collected": len(journal_text.splitlines())},
        "findings": findings,
        "summary": {
            "findings_count": len(findings),
            "critical_count": sum(1 for f in findings if f["severity"] == "critical"),
            "warning_count": sum(1 for f in findings if f["severity"] == "warning"),
            "journal_accessible": journal_meta["accessible"],
            "admin_privileges": (hasattr(os, "geteuid") and os.geteuid() == 0),
        },
        "safety": {
            "read_only": True,
            "automatic_repairs": False,
            "network_transmission": False,
            "raw_log_content_in_report": False,
        },
    }
    # uptime доступен в Linux через /proc/uptime
    try:
        report["computer"]["uptime_seconds"] = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return report, journal_text


def severity_label(value):
    return {"critical": "КРИТИЧЕСКАЯ", "warning": "ПРЕДУПРЕЖДЕНИЕ", "info": "ИНФОРМАЦИЯ"}.get(value, value)


def make_text_report(report):
    lines = []
    lines.append("{} — отчёт диагностики".format(APP_NAME))
    lines.append("Версия модуля: {}".format(report["application_version"]))
    lines.append("Дата: {}".format(report["created_at"]))
    lines.append("Компьютер: {}".format(report["computer"]["hostname"]))
    lines.append("Ядро: {}".format(report["computer"]["kernel"]))
    lines.append("Архитектура: {}".format(report["computer"]["architecture"]))
    lines.append("Административные права: {}".format("да" if report["summary"]["admin_privileges"] else "нет"))
    lines.append("Доступ к журналу: {}".format("есть" if report["summary"]["journal_accessible"] else "ограничен"))
    lines.append("")
    lines.append("ИТОГ: найдено правил с совпадениями: {} (критических: {}, предупреждений: {})".format(
        report["summary"]["findings_count"], report["summary"]["critical_count"], report["summary"]["warning_count"]))
    lines.append("")
    if report["computer"]["os"]:
        lines.append("СИСТЕМА:")
        for key in ("PRETTY_NAME", "NAME", "VERSION", "VERSION_ID", "ALT_BRANCH_ID"):
            if report["computer"]["os"].get(key):
                lines.append("  {}: {}".format(key, report["computer"]["os"][key]))
        lines.append("")
    lines.append("НЕРАБОТАЮЩИЕ СЛУЖБЫ:")
    if report["services"]["failed_units"]:
        lines.extend("  " + x for x in report["services"]["failed_units"])
    else:
        lines.append("  Не обнаружены или systemctl недоступен.")
    lines.append("")
    lines.append("РАЗДЕЛЫ ДИСКОВ:")
    for disk in report["resources"]["disks"]:
        lines.append("  {mountpoint}: занято {used} из {size} ({use_percent}), свободно {available}".format(**disk))
    if not report["resources"]["disks"]:
        lines.append("  Данные получить не удалось.")
    lines.append("")
    lines.append("РЕЗУЛЬТАТЫ АНАЛИЗА:")
    if not report["findings"]:
        lines.append("  Совпадений с текущими правилами не найдено. Это не гарантирует отсутствие неисправностей.")
    for idx, item in enumerate(report["findings"], 1):
        lines.append("{}. [{}] {} — {}".format(idx, severity_label(item["severity"]), item["rule_id"], item["title"]))
        lines.append("   Категория: {}".format(item["category"]))
        lines.append("   Основание: {}".format(item["confidence"]))
        if item.get("affected_services"):
            lines.append("   Службы: {}".format(", ".join(item["affected_services"])))
        if item.get("related_rule_ids"):
            lines.append("   Объединённые признаки: {}".format(", ".join(item["related_rule_ids"])))
        lines.append("   Рекомендация: {}".format(item["recommendation"]))
        lines.append("")
    lines.append("БЕЗОПАСНОСТЬ: модуль только собирает и анализирует данные. Исправления не выполнялись.")
    lines.append("Сетевой передачи данных не выполнялось.")
    return "\n".join(lines)



def _html_escape(value):
    """Безопасное экранирование любых значений для HTML."""
    if value is None:
        value = "—"
    return html.escape(str(value), quote=True)


def _format_uptime(seconds):
    if seconds is None:
        return "Не удалось определить"
    try:
        seconds = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "Не удалось определить"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append("{} дн.".format(days))
    if hours or days:
        parts.append("{} ч.".format(hours))
    parts.append("{} мин.".format(minutes))
    return " ".join(parts)


def make_html_report(report):
    """Формирует автономный HTML-отчёт без внешних библиотек и ресурсов."""
    computer = report.get("computer") or {}
    os_info = computer.get("os") or {}
    resources = report.get("resources") or {}
    memory = resources.get("memory") or {}
    disks = resources.get("disks") or []
    services = report.get("services") or {}
    failed_units = services.get("failed_units") or []
    journal = report.get("journal") or {}
    journal_meta = journal.get("metadata") or {}
    summary = report.get("summary") or {}
    findings = report.get("findings") or []
    safety = report.get("safety") or {}

    critical = sum(1 for item in findings if item.get("severity") == "critical")
    warning = sum(1 for item in findings if item.get("severity") == "warning")
    info = sum(1 for item in findings if item.get("severity") == "info")
    journal_accessible = bool(summary.get("journal_accessible", journal_meta.get("accessible", False)))

    if critical:
        status_class, status_title = "critical", "Обнаружены критические признаки неисправности"
        status_text = "Требуется первоочередная проверка"
    elif warning:
        status_class, status_title = "warning", "Обнаружены предупреждения"
        status_text = "Рекомендуется изучить результаты"
    elif not journal_accessible:
        status_class, status_title = "unknown", "Недостаточно данных для полной оценки"
        status_text = "Журнал системы недоступен или пуст"
    else:
        status_class, status_title = "ok", "Критических и предупреждающих совпадений не найдено"
        status_text = "По проверенным источникам явных проблем не обнаружено"

    created_at = report.get("created_at", "—")
    try:
        parsed = dt.datetime.fromisoformat(created_at)
        created_display = parsed.strftime("%d.%m.%Y %H:%M:%S %z").strip()
    except (TypeError, ValueError):
        created_display = created_at

    pretty_os = (os_info.get("PRETTY_NAME") or os_info.get("NAME")
                 or os_info.get("altlinux-release") or "Не определена")
    version = os_info.get("VERSION") or os_info.get("VERSION_ID") or "—"
    memory_total = memory.get("MemTotal", "—")
    memory_available = memory.get("MemAvailable", "—")

    def metric_card(number, label, css):
        return ('<div class="metric"><div class="metric-number {}">{}</div>'
                '<div class="metric-label">{}</div></div>').format(
                    css, _html_escape(number), _html_escape(label))

    disk_rows = []
    for disk in disks:
        disk_rows.append(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                _html_escape(disk.get("filesystem", "—")),
                _html_escape(disk.get("mountpoint", "—")),
                _html_escape(disk.get("size", "—")),
                _html_escape(disk.get("used", "—")),
                _html_escape(disk.get("available", "—")) + " (" +
                _html_escape(disk.get("use_percent", "—")) + ")"
            )
        )
    if not disk_rows:
        disk_rows.append('<tr><td colspan="5" class="muted">Данные о файловых системах получить не удалось.</td></tr>')

    service_rows = []
    for unit in failed_units:
        service_rows.append("<li><code>{}</code></li>".format(_html_escape(unit)))
    if not service_rows:
        service_rows.append('<li class="muted">systemctl не сообщил о службах в состоянии failed.</li>')

    finding_cards = []
    for index, item in enumerate(findings, 1):
        severity = item.get("severity", "info")
        severity_class = {"critical": "critical", "warning": "warning", "info": "info"}.get(severity, "info")
        severity_name = {"critical": "Критическая", "warning": "Предупреждение", "info": "Информация"}.get(severity, severity)
        patterns = item.get("evidence_patterns") or []
        finding_cards.append("""
        <article class="finding {severity_class}">
          <div class="finding-top"><span class="severity">{severity_name}</span>
            <span class="rule">{rule_id}</span></div>
          <h3>{index}. {title}</h3>
          <div class="category">{category}</div>
          <p><b>Основание:</b> {confidence}</p>
          {affected_services}
          {patterns}
          <div class="recommendation"><b>Рекомендация:</b> {recommendation}</div>
        </article>
        """.format(
            severity_class=severity_class, severity_name=_html_escape(severity_name),
            rule_id=_html_escape(item.get("rule_id", "—")), index=index,
            title=_html_escape(item.get("title", "Без названия")),
            category=_html_escape(item.get("category", "—")),
            confidence=_html_escape(item.get("confidence", "Не указано")),
            affected_services=("<p class=\"patterns\"><b>Затронутые службы:</b> {}</p>".format(
                _html_escape(", ".join(item.get("affected_services") or []))) if item.get("affected_services") else ""),
            patterns=("<p class=\"patterns\"><b>Совпавшие шаблоны:</b> {}</p>".format(
                _html_escape("; ".join(str(x) for x in patterns))) if patterns else ""),
            recommendation=_html_escape(item.get("recommendation", "Дополнительная проверка не описана."))
        ))
    if not finding_cards:
        finding_cards.append(
            '<div class="empty"><strong>Совпадений с действующими правилами не найдено.</strong>'
            '<p>Это не гарантирует полного отсутствия неисправностей: результат зависит от доступности журналов и набора правил.</p></div>'
        )

    checks = [
        ("Сбор системного журнала", "Доступен" if journal_accessible else "Недоступен / пуст", "ok" if journal_accessible else "warning"),
        ("Проверка failed-служб", "{} обнаружено".format(len(failed_units)), "warning" if failed_units else "ok"),
        ("Права администратора", "Да" if summary.get("admin_privileges") else "Нет", "ok" if summary.get("admin_privileges") else "info"),
        ("Автоматическое исправление", "Не выполнялось", "ok"),
        ("Передача данных по сети", "Не выполнялась", "ok"),
    ]
    check_rows = "".join(
        '<tr><td>{}</td><td><span class="pill {}">{}</span></td></tr>'.format(
            _html_escape(name), css, _html_escape(value))
        for name, value, css in checks
    )

    return """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ALT Диагност — {hostname}</title>
<style>
:root{{--bg:#f3f5f8;--panel:#fff;--text:#202938;--muted:#687386;--line:#e4e8ef;
--blue:#315b91;--red:#b42318;--amber:#9a6700;--green:#167647;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif}}
.wrap{{max-width:1120px;margin:30px auto;padding:0 20px}}
header{{background:#172b4d;color:white;padding:26px 30px;border-radius:16px 16px 0 0}}
.brand{{font-size:13px;letter-spacing:.12em;text-transform:uppercase;opacity:.8}}
h1{{font-size:29px;margin:7px 0 3px}} .subtitle{{opacity:.8}}
main{{background:var(--panel);padding:26px 30px;border-radius:0 0 16px 16px;box-shadow:0 8px 30px #1c2d4810}}
.status{{padding:18px 20px;border-radius:12px;border-left:5px solid;margin-bottom:20px}}
.status h2{{font-size:21px;margin:0 0 3px}} .status p{{margin:0;color:var(--muted)}}
.status.critical{{background:#fff0ef;border-color:var(--red)}} .status.warning{{background:#fff7e6;border-color:var(--amber)}}
.status.ok{{background:#eaf7ef;border-color:var(--green)}} .status.unknown{{background:#eef2f7;border-color:#64748b}}
.metrics{{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin:18px 0 28px}}
.metric{{border:1px solid var(--line);border-radius:12px;padding:16px}}
.metric-number{{font-size:30px;font-weight:750}} .metric-label{{font-size:13px;color:var(--muted)}}
.metric-number.critical{{color:var(--red)}} .metric-number.warning{{color:var(--amber)}} .metric-number.info{{color:var(--blue)}}
h2.section{{font-size:19px;margin:30px 0 12px;padding-bottom:8px;border-bottom:1px solid var(--line)}}
.grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}}
.info{{border:1px solid var(--line);border-radius:10px;padding:14px;min-width:0}}
.info .label{{font-size:12px;color:var(--muted)}} .info .value{{font-weight:600;overflow-wrap:anywhere}}
table{{width:100%;border-collapse:collapse;font-size:14px}} th,td{{text-align:left;padding:10px 9px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{color:var(--muted);font-weight:600;background:#f8fafc}} code{{overflow-wrap:anywhere}}
.finding{{border:1px solid var(--line);border-left:4px solid;border-radius:10px;padding:16px;margin:12px 0}}
.finding.critical{{border-left-color:var(--red)}} .finding.warning{{border-left-color:var(--amber)}} .finding.info{{border-left-color:var(--blue)}}
.finding h3{{margin:7px 0 2px;font-size:17px}} .finding p{{margin:8px 0}}
.finding-top{{display:flex;justify-content:space-between;gap:10px;align-items:center}}
.severity{{font-size:12px;font-weight:700;text-transform:uppercase}} .rule,.category,.muted{{color:var(--muted)}}
.rule{{font:12px ui-monospace,monospace}} .category{{font-size:13px}}
.recommendation{{background:#f6f8fb;padding:11px 13px;border-radius:8px;margin-top:10px}}
.patterns{{font-size:13px;color:var(--muted);overflow-wrap:anywhere}}
.pill{{display:inline-block;padding:3px 9px;border-radius:20px;font-size:12px;font-weight:650}}
.pill.ok{{background:#e8f5ed;color:var(--green)}} .pill.warning{{background:#fff2d5;color:var(--amber)}} .pill.info{{background:#eaf1fb;color:var(--blue)}}
.empty{{padding:18px;border:1px dashed #cbd3df;border-radius:10px}} .empty p{{margin-bottom:0;color:var(--muted)}}
footer{{color:var(--muted);font-size:12px;margin-top:28px;padding-top:15px;border-top:1px solid var(--line)}}
.actions{{display:flex;justify-content:flex-end;margin:0 0 12px}} button{{border:0;border-radius:8px;padding:10px 16px;background:#fff;color:#172b4d;cursor:pointer;font-weight:600}}
@media(max-width:700px){{.metrics{{grid-template-columns:repeat(2,1fr)}}.grid{{grid-template-columns:1fr}}header,main{{padding:20px}}h1{{font-size:24px}}}}
@media print{{body{{background:white}}.wrap{{max-width:none;margin:0;padding:0}}header,main{{border-radius:0;box-shadow:none}}.actions{{display:none}}.finding{{break-inside:avoid}}}}
</style>
</head>
<body><div class="wrap">
<div class="actions"><button onclick="window.print()">Печать / Сохранить в PDF</button></div>
<header><div class="brand">ALT Диагност · технический отчёт</div>
<h1>Отчёт диагностики компьютера</h1>
<div class="subtitle">{hostname} · {created}</div></header>
<main>
<section class="status {status_class}"><h2>{status_title}</h2><p>{status_text}</p></section>
<div class="metrics">
{metric_critical}{metric_warning}{metric_info}{metric_lines}
</div>
<h2 class="section">Сведения о компьютере</h2>
<div class="grid">
<div class="info"><div class="label">Операционная система</div><div class="value">{os_name}</div></div>
<div class="info"><div class="label">Версия</div><div class="value">{os_version}</div></div>
<div class="info"><div class="label">Ядро Linux</div><div class="value">{kernel}</div></div>
<div class="info"><div class="label">Архитектура</div><div class="value">{architecture}</div></div>
<div class="info"><div class="label">Время работы</div><div class="value">{uptime}</div></div>
<div class="info"><div class="label">Python</div><div class="value">{python_version}</div></div>
<div class="info"><div class="label">Оперативная память (всего)</div><div class="value">{memory_total}</div></div>
<div class="info"><div class="label">Доступная память</div><div class="value">{memory_available}</div></div>
</div>
<h2 class="section">Проверки и доступность данных</h2>
<table><thead><tr><th>Проверка</th><th>Результат</th></tr></thead><tbody>{check_rows}</tbody></table>
<h2 class="section">Файловые системы</h2>
<table><thead><tr><th>Устройство</th><th>Точка монтирования</th><th>Размер</th><th>Занято</th><th>Свободно (занятость)</th></tr></thead><tbody>{disk_rows}</tbody></table>
<h2 class="section">Службы в состоянии failed</h2>
<ul>{service_rows}</ul>
<h2 class="section">Результаты анализа</h2>
{finding_cards}
<footer>
Отчёт сформирован ALT Диагност v{app_version}. Проверка выполняется в режиме только чтения.
Автоматические исправления не выполнялись; сетевой передачи данных не было.
Совпадения диагностических правил являются предварительными признаками, а не безусловным подтверждением неисправности.
</footer>
</main></div></body></html>
""".format(
        hostname=_html_escape(computer.get("hostname", "Неизвестный компьютер")),
        created=_html_escape(created_display), status_class=status_class,
        status_title=_html_escape(status_title), status_text=_html_escape(status_text),
        metric_critical=metric_card(critical, "Критические", "critical"),
        metric_warning=metric_card(warning, "Предупреждения", "warning"),
        metric_info=metric_card(info, "Информационные", "info"),
        metric_lines=metric_card(journal.get("lines_collected", 0), "Строк журнала просмотрено", ""),
        os_name=_html_escape(pretty_os), os_version=_html_escape(version),
        kernel=_html_escape(computer.get("kernel", "—")),
        architecture=_html_escape(computer.get("architecture", "—")),
        uptime=_html_escape(_format_uptime(computer.get("uptime_seconds"))),
        python_version=_html_escape(computer.get("python", "—")),
        memory_total=_html_escape(memory_total), memory_available=_html_escape(memory_available),
        check_rows=check_rows, disk_rows="".join(disk_rows),
        service_rows="".join(service_rows), finding_cards="".join(finding_cards),
        app_version=_html_escape(report.get("application_version", APP_VERSION))
    )


def main():
    parser = argparse.ArgumentParser(description="ALT Диагност — локальная диагностика ALT Linux (только чтение)")
    parser.add_argument("--days", type=int, default=1, help="За сколько последних дней читать журнал (1–30, по умолчанию 1)")
    parser.add_argument("--output-dir", default=str(DEFAULT_REPORT_DIR), help="Каталог для отчётов")
    args = parser.parse_args()
    days = max(1, min(args.days, 30))
    output_dir = Path(args.output_dir).expanduser()
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print("Не удалось создать каталог отчётов: {}".format(exc), file=sys.stderr)
        return 2

    print("{} v{}".format(APP_NAME, APP_VERSION))
    print("Сбор информации. Изменения в системе не выполняются...\n")
    report, _journal_text = collect(days)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    host = re.sub(r"[^A-Za-z0-9_.-]+", "_", report["computer"]["hostname"]) or "computer"
    json_path = output_dir / "{}_{}_{}.json".format(host, stamp, "report")
    txt_path = output_dir / "{}_{}_{}.txt".format(host, stamp, "report")
    html_path = output_dir / "{}_{}_{}.html".format(host, stamp, "report")
    try:
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        txt_path.write_text(make_text_report(report), encoding="utf-8")
        html_path.write_text(make_html_report(report), encoding="utf-8")
    except OSError as exc:
        print("Ошибка сохранения отчёта: {}".format(exc), file=sys.stderr)
        return 3

    print(make_text_report(report))
    print("\nФайлы отчёта сохранены:")
    print("  {}".format(txt_path))
    print("  {}".format(json_path))
    print("  {}".format(html_path))
    if not report["summary"]["admin_privileges"]:
        print("\nВНИМАНИЕ: запуск выполнен без root. Часть системных журналов может быть недоступна.")
        print("Для полной проверки можно повторить запуск от администратора через su -.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
