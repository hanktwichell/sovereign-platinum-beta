#!/usr/bin/env python3
"""Sovereign Link's window: the game's ROM and save, hosting or joining, the code, and Play (sovereign_link.py opens it
when it is started with nothing on its command line).

The game runs as a program of its own (this same one, with a command line), as its window and this one each want to be
their process's first; it writes what the link is doing to a file (--status) that this window shows."""
import os
import subprocess
import sys
import tempfile
import tkinter as tk
from tkinter import filedialog, messagebox

import sovereign_link as link

ROOM, DIRECT = 'room', 'direct'
KEYS = ('Arrow keys move. X is A, Z is B, S is X, A is Y, Q and W are L and R, Enter is START, Backspace is SELECT. '
        'The mouse is the stylus.')


def problem(choices):
    """What stops these choices from being played, in the player's words, or None"""
    rom, save = choices['rom'], choices['save']
    if not rom:
        return 'Choose your Sovereign Platinum ROM first (the patched .nds file).'
    if not os.path.isfile(rom):
        return f'There is no file at {rom}.'
    if not save:
        return 'Choose your save, or a name for a new one (a .sav file).'
    if not os.path.isdir(os.path.dirname(os.path.abspath(save))):
        return f'The folder for the save doesn\'t exist: {os.path.dirname(save)}.'
    if os.path.isdir(save) or save.lower().endswith('.nds'):
        return 'The save has to be a .sav file.'
    if os.path.isfile(save) and os.path.getsize(save) < 0x80000:
        return 'That save is not a full DS save (512 KB). An emulator\'s save state won\'t work here.'
    if choices['way'] == ROOM:
        if not choices['relay']:
            return ('Room codes need a relay server\'s address. Put one in, or connect straight to the host\'s computer '
                    'instead.')
        if not choices['host'] and not link.clean_code(choices['code']):
            return f'A room code has {link.CODE_LENGTH} letters and digits. Your partner\'s window shows it.'
    elif not choices['host']:
        address, _, key = choices['address'].partition('/')
        if not address.strip() or not link.clean_code(key):
            return 'The host\'s address looks like 203.0.113.7/ABCD-EFGH. Your partner\'s window shows the last part.'
    return None


def arguments(choices, status):
    """The command line that plays these choices"""
    args = [choices['rom'], '--save', choices['save'], '--status', status]
    if choices['way'] == ROOM:
        args += ['--relay', choices['relay'], '--room']
        if not choices['host']:
            args.append(link.clean_code(choices['code']))
    elif choices['host']:
        args.append('--host')
    else:
        args += ['--join', choices['address'].strip()]
    return args


def program():
    """This program, to start again with a command line: the packed one is its own Python"""
    if getattr(sys, 'frozen', False):
        return [sys.executable]
    return [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sovereign_link.py')]


class Window:
    def __init__(self, root):
        self.root = root
        self.settings = link.load_settings()
        self.game = None
        self.status_file = None
        root.title('Sovereign Link')
        root.resizable(False, False)
        root.protocol('WM_DELETE_WINDOW', self.close)
        last = self.settings.get('last') if isinstance(self.settings.get('last'), dict) else {}

        def text(name, default=''):
            value = last.get(name, default)
            return tk.StringVar(root, value if isinstance(value, str) else default)

        self.rom, self.save = text('rom'), text('save')
        self.side, self.way = text('side', 'host'), text('way', ROOM)
        self.code, self.address = text('code'), text('address')
        self.relay = text('relay', link.DEFAULT_RELAY)
        if not self.relay.get():
            self.relay.set(link.DEFAULT_RELAY)
        if 'way' not in last and not link.DEFAULT_RELAY:
            self.way.set(DIRECT)

        self.body = tk.Frame(root, padx=18, pady=14)
        self.body.grid()
        self.row = 0
        self.inputs = []
        self._file('Game', self.rom, self.pick_rom)
        self._file('Save', self.save, self.pick_save)
        self._choice('World', self.side, (('host', 'Mine: my partner joins me'), ('join', "My partner's: I join them")))
        self._choice('Connect', self.way, ((ROOM, 'With a room code'), (DIRECT, "Straight to the host's computer")))
        self.relay_label, self.relay_entry = self._entry('Relay', self.relay)
        self.code_label, self.code_entry = self._entry('Code', self.code)
        self.mine = tk.Entry(self.body, width=34, font='TkFixedFont', relief='flat', state='readonly')
        self.mine.grid(row=self.row - 1, column=1, sticky='w')
        self.copy = tk.Button(self.body, text='Copy', command=self.copy_code)
        self.copy.grid(row=self.row - 1, column=2, sticky='e')
        self.hint = tk.Label(self.body, justify='left', anchor='w', wraplength=460, fg='#555555')
        self.hint.grid(row=self.row, column=1, columnspan=2, sticky='w', pady=(0, 10))
        self.status = tk.Label(self.body, justify='left', anchor='w', wraplength=460, height=2)
        self.status.grid(row=self.row + 1, column=0, columnspan=2, sticky='w', pady=(6, 0))
        self.play_button = tk.Button(self.body, text='Play', width=10, default='active', command=self.play)
        self.play_button.grid(row=self.row + 1, column=2, sticky='e', pady=(6, 0))
        tk.Label(self.body, text=KEYS, justify='left', anchor='w', wraplength=560, fg='#555555').grid(
            row=self.row + 2, column=0, columnspan=3, sticky='w', pady=(12, 0))
        for var in (self.side, self.way):
            var.trace_add('write', lambda *_: self.show())
        self.show()

    def _label(self, text):
        label = tk.Label(self.body, text=text, anchor='w', width=8)
        label.grid(row=self.row, column=0, sticky='nw', pady=4)
        return label

    def _entry(self, name, var):
        label = self._label(name)
        entry = tk.Entry(self.body, textvariable=var, width=52)
        entry.grid(row=self.row, column=1, sticky='w', pady=4)
        self.inputs.append(entry)
        self.row += 1
        return label, entry

    def _file(self, name, var, pick):
        self._entry(name, var)
        button = tk.Button(self.body, text='Choose...', command=pick)
        button.grid(row=self.row - 1, column=2, sticky='e', padx=(8, 0))
        self.inputs.append(button)

    def _choice(self, name, var, options):
        self._label(name)
        for value, text in options:
            button = tk.Radiobutton(self.body, text=text, value=value, variable=var)
            button.grid(row=self.row, column=1, sticky='w')
            self.inputs.append(button)
            self.row += 1

    # --- the form ---
    def choices(self):
        return dict(rom=self.rom.get().strip(), save=self.save.get().strip(), host=self.side.get() == 'host',
                    way=self.way.get(), code=self.code.get(), address=self.address.get(), relay=self.relay.get().strip())

    def show(self):
        """The code's line and its hint, for the choices made"""
        host, room = self.side.get() == 'host', self.way.get() == ROOM
        code = link.show_code(self.settings['code'])
        for widget in (self.relay_label, self.relay_entry):
            widget.grid() if room else widget.grid_remove()
        self.code_label.config(text='Your code' if host else ('Code' if room else 'Address'))
        self.code_entry.config(textvariable=self.code if room else self.address)
        if host:
            self.code_entry.grid_remove()
            self.mine.grid()
            self.copy.grid()
            self.mine.config(state='normal')
            self.mine.delete(0, 'end')
            self.mine.insert(0, code if room else f'YOUR_ADDRESS/{code}')
            self.mine.config(state='readonly')
        else:
            self.mine.grid_remove()
            self.copy.grid_remove()
            self.code_entry.grid()
        self.hint.config(text={
            (True, True): 'Send this code to your partner. It stays the same each time you host.',
            (True, False): f'Send your partner your internet address with this code after it. Your router has to send '
                           f'port {link.DEFAULT_PORT} to this computer.',
            (False, True): "Your partner's window shows the code.",
            (False, False): "Your partner's address, a slash, and their code: 203.0.113.7/ABCD-EFGH",
        }[host, room])

    def copy_code(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.mine.get())
        self.say('Copied.')

    def pick_rom(self):
        path = filedialog.askopenfilename(title='Your Sovereign Platinum ROM',
                                          filetypes=[('DS ROM', '*.nds'), ('All files', '*')])
        if path:
            self.rom.set(path)
            if not self.save.get():
                self.save.set(os.path.splitext(path)[0] + '.sav')

    def pick_save(self):
        path = filedialog.asksaveasfilename(title='Your save (an existing one is loaded, not replaced)', confirmoverwrite=False,
                                            defaultextension='.sav', filetypes=[('DS save', '*.sav'), ('All files', '*')])
        if path:
            self.save.set(path)

    def say(self, text):
        self.status.config(text=text)

    # --- the game ---
    def play(self):
        if self.game:
            return
        choices = self.choices()
        wrong = problem(choices)
        if wrong:
            self.say(wrong)
            return
        self.settings['last'] = dict(rom=choices['rom'], save=choices['save'], side=self.side.get(), way=choices['way'],
                                     code=choices['code'], address=choices['address'], relay=choices['relay'])
        link.save_settings(self.settings)
        handle, self.status_file = tempfile.mkstemp(prefix='sovereign_link_', suffix='.txt')
        os.close(handle)
        try:
            self.game = subprocess.Popen(program() + arguments(choices, self.status_file), stdin=subprocess.DEVNULL)
        except OSError as e:
            self.say(f'The game could not be started: {e}')
            self._forget_status()
            return
        for widget in self.inputs + [self.play_button]:
            widget.config(state='disabled')
        self.say('Starting the game...')
        self.root.after(250, self.watch)

    def read_status(self):
        try:
            with open(self.status_file, encoding='utf-8') as f:
                return f.read().strip()
        except OSError:
            return ''

    def _forget_status(self):
        try:
            os.remove(self.status_file)
        except OSError:
            pass
        self.status_file = None

    def watch(self):
        text = self.read_status()
        code = self.game.poll()
        if code is None:
            if text:
                self.say(text)
            self.root.after(250, self.watch)
            return
        self.game = None
        self._forget_status()
        for widget in self.inputs + [self.play_button]:
            widget.config(state='normal')
        self.show()
        self.say('The game was closed.' if code == 0 else text or 'The game stopped with an error.')

    def close(self):
        if self.game and not messagebox.askokcancel('Sovereign Link', 'The game is still open, and stays open. Close '
                                                    'this window anyway?', parent=self.root):
            return
        self.root.destroy()


def main():
    root = tk.Tk()
    Window(root)
    root.mainloop()


if __name__ == '__main__':
    sys.exit(main())
