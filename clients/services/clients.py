"""Adding a client — one implementation behind the app's Add Client and Thunder AI."""
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from .. import permissions
from ..models import Client, Employee
from ..utils.phone_utils import digits10


def new_client_fields(actor, data):
    """Validate an add-client payload into Client kwargs; ValueError says why not.

    Name, phone and date of birth are required (the DOB drives the birthday and
    retirement alerts); PAN is optional but checked when typed. A phone already
    on a client is refused. An employee's client maps to them; an admin picks
    anyone (`mapped_to_id`) or leaves it unmapped.
    """
    from ..forms import validate_dob, validate_pan

    name, phone = str(data.get("name") or "").strip(), str(data.get("phone") or "").strip()
    email = str(data.get("email") or "").strip()[:254]
    if not name:
        raise ValueError("Client name is required.")
    if not phone:
        raise ValueError("Phone number is required.")
    try:
        pan = validate_pan(data.get("pan"))
        dob = validate_dob(data.get("date_of_birth"))
        if email:
            validate_email(email)
    except ValidationError as e:
        raise ValueError(e.messages[0])
    digits = digits10(phone)
    if len(digits) >= 10 and Client.objects.filter(phone__endswith=digits).exists():
        raise ValueError("A client with this phone number already exists.")

    mapped_to = permissions.get_employee(actor)
    if permissions.is_admin(actor):
        raw = data.get("mapped_to_id")
        mapped_to = None if raw in (None, "", 0) else Employee.objects.filter(pk=raw, active=True).first()
    return {"name": name[:255], "phone": phone[:15], "email": email or None, "pan": pan,
            "address": str(data.get("address") or "").strip() or None, "date_of_birth": dob,
            "mapped_to": mapped_to, "status": "Mapped" if mapped_to else "Unmapped"}


def create_client(actor, data):
    return Client.objects.create(**new_client_fields(actor, data))
