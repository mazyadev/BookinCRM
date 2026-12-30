import os
from datetime import datetime, timezone

from sqlalchemy import URL, create_engine, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import sessionmaker

from models import Base, Booking


def database_url():
    return URL.create(
        "postgresql+psycopg",
        username=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        database=os.environ["DB_NAME"],
    )


class Bookings:
    def __init__(self, url):
        self.engine = create_engine(
            url, pool_pre_ping=True, hide_parameters=True, connect_args={"connect_timeout": 5}
        )
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def initialize(self):
        Base.metadata.create_all(self.engine)

    def create(self, user_id: int, service: str, name: str, phone: str,
               starts_at: datetime) -> Booking | None:
        if starts_at <= datetime.now(timezone.utc) or any(
            (starts_at.minute, starts_at.second, starts_at.microsecond)
        ):
            raise ValueError("Выберите будущий час")
        statement = (
            insert(Booking)
            .values(user_id=user_id, service=service, name=name, phone=phone,
                    starts_at=starts_at)
            .on_conflict_do_nothing(
                index_elements=[Booking.starts_at], index_where=Booking.cancelled.is_(False)
            )
            .returning(Booking)
        )
        with self.sessions.begin() as session:
            return session.scalar(statement)

    @staticmethod
    def _upcoming(user_id):
        return (
            Booking.user_id == user_id,
            Booking.cancelled.is_(False),
            Booking.starts_at > func.now(),
        )

    def upcoming(self, user_id: int) -> list[Booking]:
        statement = select(Booking).where(*self._upcoming(user_id)).order_by(Booking.starts_at)
        with self.sessions() as session:
            return list(session.scalars(statement))

    def cancel(self, user_id: int, booking_id: int) -> Booking | None:
        statement = (
            update(Booking)
            .where(Booking.id == booking_id, *self._upcoming(user_id))
            .values(cancelled=True)
            .returning(Booking)
        )
        with self.sessions.begin() as session:
            return session.scalar(statement)
