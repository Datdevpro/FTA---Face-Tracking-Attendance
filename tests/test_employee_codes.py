from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.employees import router
from app.core.database import Base, get_db
from app.core.dependencies import get_current_user
from app.models.attendance import AttendanceRecord, WorkSchedule
from app.models.department import Department
from app.models.employee import Employee
from app.models.employee_greeting import EmployeeGreeting
from app.models.face_encoding import FaceEncoding
from app.services import employee_greetings as greetings


@pytest.fixture
def employee_api(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    app = FastAPI()
    app.include_router(router)

    def get_test_db():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = get_test_db
    app.dependency_overrides[get_current_user] = lambda: object()
    monkeypatch.setattr(greetings, "generate", AsyncMock())
    with TestClient(app) as client:
        yield client, sessions
    engine.dispose()


def test_create_generates_code_and_preserves_it_on_update(employee_api):
    client, sessions = employee_api
    created = client.post("/api/employees", json={"full_name": "An"})
    assert created.status_code == 201
    employee = created.json()
    assert employee["employee_code"] in {f"LYD{n:03d}" for n in range(100)}
    updated = client.put(f"/api/employees/{employee['id']}", json={"full_name": "Binh"})
    assert updated.status_code == 200
    assert updated.json()["employee_code"] == employee["employee_code"]
    with sessions() as db:
        assert db.get(Employee, employee["id"]).employee_code == employee["employee_code"]


def test_client_cannot_choose_code_when_creating(employee_api):
    client, _ = employee_api
    response = client.post("/api/employees", json={"full_name": "An", "employee_code": "CUSTOM"})
    assert response.status_code == 201
    assert response.json()["employee_code"].startswith("LYD0")


def test_all_100_codes_are_unique_and_exhaustion_is_reported(employee_api):
    client, sessions = employee_api
    codes = set()
    for number in range(100):
        response = client.post("/api/employees", json={"full_name": f"Employee {number}"})
        assert response.status_code == 201
        codes.add(response.json()["employee_code"])
    assert codes == {f"LYD{n:03d}" for n in range(100)}
    response = client.post("/api/employees", json={"full_name": "No free code"})
    assert response.status_code == 409
    assert "LYD000" in response.json()["detail"]
    assert "LYD099" in response.json()["detail"]
    with sessions() as db:
        assert db.query(Employee).count() == 100
        assert db.query(EmployeeGreeting).count() == 100


def test_inactive_employee_codes_are_not_reused(employee_api):
    client, sessions = employee_api
    with sessions() as db:
        db.add_all([
            Employee(employee_code=f"LYD{n:03d}", full_name="Inactive", is_active=False)
            for n in range(99)
        ])
        db.commit()
    response = client.post("/api/employees", json={"full_name": "An"})
    assert response.status_code == 201
    assert response.json()["employee_code"] == "LYD099"


def test_code_collision_retries_without_losing_existing_employee(employee_api, monkeypatch):
    from app.api.employees import _create_employee_with_random_code

    _, sessions = employee_api
    with sessions() as db:
        db.add(Employee(employee_code="LYD000", full_name="Existing"))
        db.commit()
        query = db.query
        stale_codes = Mock()
        stale_codes.filter.return_value.all.return_value = []
        monkeypatch.setattr(
            db, "query",
            lambda *entities: stale_codes if entities == (Employee.employee_code,) else query(*entities),
        )
        monkeypatch.setattr("app.api.employees.random.SystemRandom.shuffle", lambda self, codes: None)
        employee = _create_employee_with_random_code(db, {"full_name": "New"})
        db.commit()
        assert employee.employee_code == "LYD001"
        assert query(Employee).filter(Employee.employee_code == "LYD000").one().full_name == "Existing"
        assert query(Employee).count() == 2
