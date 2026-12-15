from __future__ import annotations

from typing import Dict


def render_signup_verification(locale: str, code: str) -> Dict[str, str]:
    if locale.lower().startswith("ru"):
        subject = "Подтверждение регистрации"
        body = f"Ваш код подтверждения: {code}"
    else:
        subject = "Confirm your registration"
        body = f"Your verification code: {code}"
    return {"subject": subject, "body": body}


def render_login_code(locale: str, code: str) -> Dict[str, str]:
    if locale.lower().startswith("ru"):
        return {"subject": "Код для входа", "body": f"Ваш одноразовый код для входа: {code}"}
    return {"subject": "Your sign-in code", "body": f"Your one-time sign-in code: {code}"}


def render_password_reset(locale: str, code: str) -> Dict[str, str]:
    if locale.lower().startswith("ru"):
        subject = "Сброс пароля"
        body = f"Ваш код для сброса пароля: {code}"
    else:
        subject = "Password reset"
        body = f"Your password reset code: {code}"
    return {"subject": subject, "body": body}


def render_guest_order_link(
    locale: str, order_id: str, magic_link: str
) -> Dict[str, str]:
    if locale.lower().startswith("ru"):
        subject = f"Ссылка для отслеживания заказа #{order_id}"
        body = f"""
Здравствуйте!

Ваш заказ #{order_id} успешно создан.

Для отслеживания статуса заказа и получения информации о доставке используйте эту ссылку:
{magic_link}

Ссылка действительна в течение 30 дней.

С уважением,
Команда магазина
        """.strip()
    else:
        subject = f"Order tracking link for #{order_id}"
        body = f"""
Hello!

Your order #{order_id} has been successfully created.

To track your order status and get delivery information, use this link:
{magic_link}

The link is valid for 30 days.

Best regards,
Store Team
        """.strip()
    return {"subject": subject, "body": body}
