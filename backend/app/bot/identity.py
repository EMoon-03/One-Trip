"""Who is running this command? A Discord account maps to exactly one User.

There's no sign-up: the first command someone runs creates their User row,
keyed by their Discord id. Discord already authenticated them, and every
interaction carries their id, so the bot never handles passwords or tokens.
"""

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from ..models import User


def get_or_create_user(session: Session, discord_id: int | str, display_name: str) -> User:
    key = str(discord_id)
    user = session.exec(select(User).where(User.discord_id == key)).first()
    name = (display_name or "").strip()[:100] or "Traveller"
    if user is None:
        user = User(discord_id=key, display_name=name, email_notifications=False)
        session.add(user)
        try:
            session.commit()
        except IntegrityError:
            # Their first two commands raced; the other one created the row.
            session.rollback()
            return session.exec(select(User).where(User.discord_id == key)).one()
        session.refresh(user)
    elif user.display_name != name:
        user.display_name = name  # follow renames, so reminders greet them right
        session.add(user)
        session.commit()
        session.refresh(user)
    return user
