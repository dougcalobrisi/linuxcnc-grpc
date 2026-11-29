"""
A linuxcnc.command() stand-in for tests that check the calls a handler made
with MagicMock's assertions.

The server needs LinuxCNC's command serial (LinuxCNC 2.9 and newer): it
refuses to connect without one, and judges whether LinuxCNC took a message
by whether the serial moved. So this stand-in has an int ``serial`` that
every method call advances by one, as a write LinuxCNC takes does. A
method given a side_effect of its own (an exception, say) does not advance
it: that call wrote nothing.
"""

from unittest.mock import DEFAULT, MagicMock

# Ahead of the stat stand-in's echo serial (conftest: 1234), as on a real
# LinuxCNC, where the echo read before a send is behind the serial it gets.
FIRST_COMMAND_SERIAL = 2000


class SerialCountingCommand(MagicMock):
    def __init__(self, *arguments, first_serial=FIRST_COMMAND_SERIAL, **keyword_arguments):
        super().__init__(*arguments, **keyword_arguments)
        self.serial = first_serial

    def _get_child_mock(self, **keyword_arguments):
        method = MagicMock(**keyword_arguments)
        command = self

        def take_the_write(*_arguments, **_keyword_arguments):
            command.serial += 1
            return DEFAULT

        method.side_effect = take_the_write
        return method


def serial_counting_command(first_serial=FIRST_COMMAND_SERIAL):
    return SerialCountingCommand(first_serial=first_serial)
