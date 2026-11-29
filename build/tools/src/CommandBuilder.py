import argparse


# CommandFormatter: How to format the help page on the CLI
class CommandFormatter(argparse.MetavarTypeHelpFormatter, argparse.RawTextHelpFormatter):
    pass


# BaseCommandBuilder: Base class for shared CLI handling. Subclasses declare their arguments (including any
# command they accept) in _addArguments and post-process/validate parsed values in parseArgs.
class BaseCommandBuilder():
    def __init__(self, description: str):
        self._argParser = argparse.ArgumentParser(description=description, formatter_class=CommandFormatter)
        self._addArguments()
        self._args = argparse.Namespace()

    def parse(self) -> argparse.Namespace:
        self._args = self._argParser.parse_args()
        self.parseArgs()
        return self._args

    # parseArgs: hook to validate or convert self._args after parsing (report problems with self._argParser.error)
    def parseArgs(self):
        pass

    # _addArguments: hook to add the subclass's arguments to self._argParser
    def _addArguments(self):
        pass
