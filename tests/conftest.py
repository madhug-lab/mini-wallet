import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import main
from database import Base, get_db


@pytest.fixture()
def client(tmp_path):
    # every test gets its own empty database file
    db_path = (tmp_path / "test.db").as_posix()
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    # make the app use the test database instead of wallet.db
    main.app.dependency_overrides[get_db] = override_get_db
    main._attempts.clear()  # reset the rate limiter

    yield TestClient(main.app)

    main.app.dependency_overrides.clear()
    main._attempts.clear()
    engine.dispose()