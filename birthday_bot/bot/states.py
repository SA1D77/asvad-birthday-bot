from aiogram.fsm.state import State, StatesGroup


class Registration(StatesGroup):
    code = State()


class ImportFlow(StatesGroup):
    waiting_file = State()


class Search(StatesGroup):
    query = State()


class AddEmployee(StatesGroup):
    name = State()
    birthday = State()
    greeting = State()


class EditEmployee(StatesGroup):
    value = State()


class ManualLink(StatesGroup):
    user = State()


class EditDelivery(StatesGroup):
    text = State()


class SettingInput(StatesGroup):
    value = State()


class AddAdmin(StatesGroup):
    user = State()


class AddImage(StatesGroup):
    photo = State()
