"""Why an appointment was not made or changed. The texts are in `messages.CODES`."""


class Refused(Exception):
    """Nothing was booked, moved or canceled. `field`: Square's name of what it did not accept."""

    def __init__(self, code: str, *, field: str = ''):
        super().__init__(code)
        self.code = code
        self.field = field


class NeedClient(Exception):
    """Square has profiles that may be this client, or somebody else with the same phone: a person decides."""

    def __init__(self, profiles):
        super().__init__(len(profiles))
        self.profiles = profiles
