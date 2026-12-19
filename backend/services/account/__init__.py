# Account identity and authorization services (P1).
# Routes call services only - never query collections directly.
#
# identity.py      one reading of the users-document facts authorization needs
# account_type.py  account kind derived from authoritative role membership
# verdict.py       small allowed/denied/unknown authorization verdict