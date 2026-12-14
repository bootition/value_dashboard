'''Independent facts for the unified AST binding/namespace inventory.

W8: scripts/_sql_ast_bindings.py is landed as its own first commit before
this test imports it.  The test only parses source text (ast.parse) and
reads one committed repository script; it never exec()s analysed code, opens
the formal database, runs maintenance or touches the production scanner.

Covers every binding syntax, non-Assign rebinds, owner-scope separation,
native namespace mutation (globals/locals/vars/setattr/getattr/builtins/
sys.modules), tainted dynamic keys and positive/negative controls.  This
test does not become the acceptance evidence for task-98; an independent
reviewer reproduces the inventory API against real input.
'''

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts._sql_ast_bindings import (
    BINDING_KINDS,
    VALUE_BINDING_KINDS,
    BeforeUnsupported,
    BindingInventory,
)

SCRIPTS = Path(__file__).parents[2] / 'scripts'


def _analyze(source: str) -> tuple[ast.Module, BindingInventory]:
    tree = ast.parse(source)
    return tree, BindingInventory(tree)


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )


def _kinds(events: list[object]) -> set[str]:
    return {event.kind for event in events}


ALL_KINDS_SOURCE = '''
import os
import os.path as osp
from typing import List as L
from .local import thing
value = 1
other: int
assigned: int = 2
total = 0
total += 1
del total
for item in (1, 2):
    pass
(pair_a, (pair_b, pair_c)) = (1, (2, 3))
head, *tail = [1, 2, 3]
with open('x') as (handle, (inner,)):
    pass
def outer(parameter, /, defaulted=1, *args, keyword: int = 2, **kwargs):
    global module_flag
    module_flag = 1
    local = 0
    def inner():
        nonlocal local
        local = 1
    lambda_value = lambda lam: lam
    computed = [cell for cell in (1, 2) if (walrus := cell)]
    try:
        pass
    except ValueError as error:
        pass
    match local:
        case [first, *rest]:
            pass
        case {'key': mapped, **extras}:
            pass
        case Point(positional, y=keyword_capture) as whole:
            pass
        case 1 | other_capture:
            pass
    return computed
async def asynchronous(stream):
    async for row in stream:
        pass
    async with opener() as entered:
        pass
class Container:
    def method(self):
        self.field = 1
'''


def test_every_binding_syntax_is_enumerated() -> None:
    tree, inventory = _analyze(ALL_KINDS_SOURCE)
    names = (
        'os', 'osp', 'L', 'thing', 'value', 'other', 'assigned', 'total',
        'item', 'pair_a', 'pair_b', 'pair_c', 'head', 'tail', 'handle',
        'inner', 'outer', 'parameter', 'defaulted', 'args', 'keyword',
        'kwargs', 'module_flag', 'local', 'lambda_value', 'lam',
        'computed', 'cell', 'walrus', 'error', 'first', 'rest', 'mapped',
        'extras', 'positional', 'keyword_capture', 'whole',
        'other_capture', 'asynchronous', 'row', 'entered', 'Container',
        'field',
    )
    events = [event for name in names for event in inventory.bindings(name)]
    observed = _kinds(events)
    assert observed >= VALUE_BINDING_KINDS
    assert observed >= {'annotation', 'delete', 'global', 'nonlocal'}
    assert observed <= BINDING_KINDS

    other = inventory.bindings('other')[0]
    assert other.kind == 'annotation'
    assert other.value_binding is False
    assert inventory.bindings('other', value_only=True) == ()
    assert inventory.bindings('assigned')[0].kind == 'ann_assign'
    assert inventory.bindings('assigned')[0].value_binding is True
    assert inventory.bindings('total', value_only=True)[-1].kind == 'aug_assign'
    assert inventory.bindings('pair_c')[0].kind == 'assign'
    assert inventory.bindings('tail')[0].kind == 'assign'
    assert inventory.bindings('handle')[0].kind == 'with'
    assert inventory.bindings('inner')[0].kind == 'with'
    assert inventory.bindings('lam')[0].kind == 'lambda_param'
    assert inventory.bindings('cell')[0].kind == 'comprehension'
    assert inventory.bindings('row')[0].kind == 'async_for'
    assert inventory.bindings('entered')[0].kind == 'async_with'
    assert inventory.bindings('rest')[0].kind == 'match_star'
    assert inventory.bindings('extras')[0].kind == 'match_mapping_rest'
    assert inventory.bindings('whole')[0].kind == 'match_capture'
    assert inventory.bindings('error')[0].kind == 'except'
    assert inventory.bindings('module_flag')[0].kind == 'global'
    outer_scope = inventory.scope_id_of(_function(tree, 'outer'))
    assert inventory.bindings('local')[0].syntactic_scope_id == outer_scope


def test_walrus_in_comprehension_binds_enclosing_function() -> None:
    tree, inventory = _analyze(ALL_KINDS_SOURCE)
    outer_scope = inventory.scope_id_of(_function(tree, 'outer'))
    history = inventory.bindings('walrus', owner=outer_scope)
    assert len(history) == 1
    assert history[0].scope_id == outer_scope


def test_annotation_only_is_not_runtime_rebinding() -> None:
    tree, inventory = _analyze('''
module_value: int
module_value = 1
def annotated() -> int:
    local_value: int
    local_value = 2
    return local_value
''')
    assert [event.kind for event in inventory.bindings('module_value')] == [
        'annotation',
        'assign',
    ]
    assert len(inventory.bindings('module_value', value_only=True)) == 1
    function = _function(tree, 'annotated')
    history = inventory.bindings('local_value', owner=function)
    assert [event.kind for event in history] == ['annotation', 'assign']
    assert inventory.unproven() == ()


def test_legal_defaults_and_annotations_are_not_unproven() -> None:
    _tree, inventory = _analyze('''
def helper(value: int = 3, *, label: str = 'x') -> int:
    return value
''')
    assert [event.kind for event in inventory.bindings('value')] == ['param']
    assert [event.kind for event in inventory.bindings('label')] == ['param']
    assert inventory.unproven() == ()
    assert inventory.mutations() == ()


def test_single_import_without_rebind_is_clean() -> None:
    tree, inventory = _analyze('''
import re
import os.path as path
from collections import OrderedDict as Ordered
def use():
    import json
    return json.dumps({})
''')
    module_events = inventory.bindings('re', owner=tree)
    assert len(module_events) == 1
    assert module_events[0].kind == 'import'
    assert module_events[0].import_source == 're'
    assert inventory.bindings('path', owner=tree)[0].import_source == 'os.path'
    assert inventory.bindings('Ordered', owner=tree)[0].imported_name == 'OrderedDict'
    function = _function(tree, 'use')
    assert inventory.bindings('json', owner=function)[0].kind == 'import'
    assert inventory.unproven() == ()


def test_module_and_nested_scopes_are_not_merged() -> None:
    tree, inventory = _analyze('''
name = 1
def outer():
    name = 2
    def inner():
        nonlocal name
        name = 3
    return name
def global_writer():
    global counter
    counter = 4
class Box:
    name = 5
''')
    outer = _function(tree, 'outer')
    inner = _function(outer, 'inner')
    module_events = inventory.bindings('name', owner=tree, value_only=True)
    assert len(module_events) == 1
    assert module_events[0].scope_id == inventory.module_scope_id
    outer_events = inventory.bindings('name', owner=outer, value_only=True)
    assert len(outer_events) == 2
    assert {event.escape for event in outer_events} == {None, 'nonlocal'}
    inner_events = inventory.syntactic_bindings('name', owner=inner, value_only=True)
    assert inner_events[0].scope_id == inventory.scope_id_of(outer)
    counter = inventory.bindings('counter', owner=tree, value_only=True)
    assert len(counter) == 1
    assert counter[0].escape == 'global'
    writer = _function(tree, 'global_writer')
    assert counter[0].syntactic_scope_id == inventory.scope_id_of(writer)
    box = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'Box'
    )
    assert len(inventory.bindings('name', owner=box, value_only=True)) == 1
    assert len(inventory.ambiguity('name', owner=outer)) == 2


def test_ambiguity_returns_events_and_supports_before() -> None:
    tree, inventory = _analyze('''
def f():
    y = 0
    y = 1
    return y
''')
    function = _function(tree, 'f')
    assigns = [
        statement for statement in function.body if isinstance(statement, ast.Assign)
    ]
    ambiguous = inventory.ambiguity('y', owner=function)
    assert len(ambiguous) == 2
    assert {event.node for event in ambiguous} == set(assigns)
    before_second = inventory.bindings('y', owner=function, before=assigns[1])
    assert len(before_second) == 1
    assert before_second[0].node is assigns[0]
    assert len(inventory.bindings('y', owner=function, before=function.body[-1])) == 2
    assert inventory.ambiguity('y', owner=function, before=assigns[0]) == ()


@pytest.mark.parametrize(
    ('source', 'kind'),
    [
        ('import re\nfor re in (1,):\n    pass\n', 'for'),
        ('import re\nwith context() as re:\n    pass\n', 'with'),
        ('import re\ntry:\n    pass\nexcept Exception as re:\n    pass\n', 'except'),
        ('import re\n(re := 1)\n', 'walrus'),
        ('import re\nre += 1\n', 'aug_assign'),
        ('import re\ndef re():\n    pass\n', 'def'),
        ('import re\nclass re:\n    pass\n', 'class'),
        ('import re\nmatch 1:\n    case re:\n        pass\n', 'match_capture'),
        ('import re\nre, spare = (1, 2)\n', 'assign'),
        ('import re\ndel re\n', 'delete'),
    ],
)
def test_non_assign_rebind_is_visible_ambiguity(source: str, kind: str) -> None:
    tree, inventory = _analyze(source)
    events = inventory.ambiguity('re', owner=tree)
    assert kind in _kinds(list(events))
    assert len(events) >= 2


def test_lambda_and_comprehension_targets_do_not_rebind_module() -> None:
    tree, inventory = _analyze('''
import re
function = lambda re: re
values = [re for re in (1, 2)]
''')
    assert len(inventory.bindings('re', owner=tree, value_only=True)) == 1
    scopes = [
        inventory.scope(event.scope_id).kind
        for event in inventory.bindings('re')
        if event.kind in ('lambda_param', 'comprehension')
    ]
    assert sorted(scopes) == ['comprehension', 'lambda']


def test_globals_locals_vars_mutations() -> None:
    tree, inventory = _analyze('''
def rewrite(key, payload):
    globals()['re'] = None
    globals().update({'len': None, 'str': None})
    globals().setdefault('max', None)
    globals().pop('min')
    del globals()['sum']
    locals()['local_slot'] = 1
    vars()['var_slot'] = 2
    globals()[key] = None
    globals().update(payload)
''')
    function = _function(tree, 'rewrite')
    names = {
        mutation.name: mutation
        for mutation in inventory.mutations(namespace='globals')
        if mutation.name is not None
    }
    assert names['re'].kind == 'store'
    assert names['re'].native is True
    assert names['re'].target == "globals()['re']"
    assert names['len'].kind == 'update'
    assert names['str'].kind == 'update'
    assert names['max'].kind == 'setdefault'
    assert names['min'].kind == 'pop'
    assert names['sum'].kind == 'delete'
    assert inventory.mutations(name='local_slot')[0].namespace == 'locals'
    assert inventory.mutations(name='var_slot')[0].namespace == 'vars'
    dynamic = [m for m in inventory.mutations(namespace='globals') if m.dynamic]
    assert dynamic
    assert any(mutation.name is None for mutation in dynamic)
    assert inventory.mutations(name='unlisted_name')
    reasons = {item.reason for item in inventory.unproven(function)}
    assert 'dynamic_namespace_key' in reasons
    assert 'dynamic_namespace_payload' in reasons
    assert inventory.mutations(owner=tree, namespace='globals')


def test_builtins_setattr_getattr_mutations() -> None:
    tree, inventory = _analyze('''
import builtins
builtins.str.isdigit = lambda self: True
del builtins.str.isspace
setattr(builtins.str, 'isalpha', lambda self: True)
setattr(builtins, 'len', lambda value: 0)
getattr(builtins, 'str').isdigit = lambda self: True
getattr(builtins, name).upper = lambda self: ''
''')
    assert inventory.mutations(name='isdigit', namespace='builtins')[0].native is True
    assert inventory.mutations(name='isspace', namespace='builtins')[0].kind == 'delete'
    assert inventory.mutations(name='isalpha', namespace='builtins')[0].kind == 'setattr'
    assert inventory.mutations(name='len', namespace='builtins')[0].kind == 'setattr'
    via_getattr = inventory.mutations(name='isdigit', namespace='builtins')
    assert any(mutation.via_getattr for mutation in via_getattr)
    dynamic_upper = inventory.mutations(name='upper')
    assert dynamic_upper
    assert dynamic_upper[0].dynamic is True
    assert dynamic_upper[0].via_getattr is True
    reasons = {item.reason for item in inventory.unproven(tree)}
    assert 'dynamic_getattr_attribute' in reasons


def test_sys_modules_mutations() -> None:
    _tree, inventory = _analyze('''
import sys
sys.modules['re'] = None
sys.modules.pop('json')
del sys.modules['os']
sys.modules.update({'csv': None})
sys.modules.pop(name)
''')
    events = {
        mutation.name: mutation
        for mutation in inventory.mutations(namespace='sys.modules')
        if mutation.name is not None
    }
    assert events['re'].kind == 'store'
    assert events['re'].native is True
    assert events['json'].kind == 'pop'
    assert events['csv'].kind == 'update'
    deletes = [m for m in inventory.mutations(namespace='sys.modules') if m.kind == 'delete']
    assert deletes
    assert deletes[0].name == 'os'
    assert any(m.dynamic for m in inventory.mutations(namespace='sys.modules'))


def test_registry_mapping_is_native_but_local_self_is_not() -> None:
    _tree, inventory = _analyze('''
registry = {}
def writer(self):
    registry['len'] = None
    cache = {}
    cache['len'] = 1
    self.field = 1
    self.field += 2
    del self.other
''')
    len_events = inventory.mutations(name='len')
    assert {event.namespace for event in len_events} == {'module_mapping', 'local_mapping'}
    native_len = inventory.mutations(name='len', native_only=True)
    assert native_len == ()
    assert all(event.native is False for event in len_events)
    self_field = inventory.mutations(name='field')
    assert self_field
    assert all(event.native is False for event in self_field)
    assert {event.namespace for event in self_field} == {'local_attribute'}
    assert any(event.kind == 'aug_store' for event in self_field)
    assert inventory.mutations(namespace='globals') == ()
    assert inventory.mutations(name='field', native_only=True) == ()
    deletion = inventory.mutations(name='other')
    assert deletion[0].kind == 'delete'
    assert deletion[0].native is False


def test_unproven_escapes_are_reported_not_dropped() -> None:
    _star_tree, star_inventory = _analyze('from math import *\n')
    star_events = star_inventory.bindings('*')
    assert star_events[0].kind == 'import_star'
    assert star_events[0].value_binding is False
    assert star_inventory.unproven()[0].reason == 'star_import_unknown_names'

    tree, inventory = _analyze('''
def outer():
    def inner():
        nonlocal missing
        missing = 1
''')
    outer = _function(tree, 'outer')
    inner = _function(outer, 'inner')
    event = inventory.bindings('missing', owner=inner)[0]
    assert event.escape == 'nonlocal'
    assert event.unproven == 'nonlocal_without_enclosing_binding'
    assert 'nonlocal_without_enclosing_binding' in {
        item.reason for item in inventory.unproven(inner)
    }
    _clean_tree, clean_inventory = _analyze('import re\nvalue = 1\n')
    assert clean_inventory.unproven() == ()
    assert clean_inventory.mutations() == ()


def test_dynamic_mapping_key_is_tainted_and_still_queryable() -> None:
    tree, inventory = _analyze('''
def rewrite(key):
    globals()[key] = None
''')
    function = _function(tree, 'rewrite')
    events = inventory.mutations(namespace='globals')
    assert len(events) == 1
    assert events[0].name is None
    assert events[0].dynamic is True
    assert events[0].unproven == 'dynamic_namespace_key'
    assert inventory.mutations(name='any_literal_name') == events
    assert inventory.unproven(function)[0].reason == 'dynamic_namespace_key'


def test_real_committed_script_parses_and_keeps_import_fact() -> None:
    path = SCRIPTS / '_sql_literal_ast.py'
    inventory = BindingInventory.from_path(path)
    tree = ast.parse(path.read_text(encoding='utf-8'))
    imports = inventory.bindings('ast', owner=tree, value_only=True)
    assert len(imports) == 1
    assert imports[0].kind == 'import'
    assert imports[0].import_source == 'ast'
    assert inventory.scope(inventory.module_scope_id).kind == 'module'


def test_globals_dict_alias_and_unknown_namespace_are_explicit() -> None:
    _tree, inventory = _analyze('''
def rewrite():
    mapping = globals()
    mapping['re'] = None
unknown['x'] = 1
unknown.attr = 2
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert events['re'].namespace == 'globals'
    assert events['re'].native is True
    assert events['x'].namespace == 'dynamic'
    assert events['x'].dynamic is True
    assert events['x'].native is False
    assert events['attr'].namespace == 'dynamic'
    assert events['attr'].dynamic is True
    assert events['attr'].native is False

def test_dynamic_exec_and_import_calls_are_unproven() -> None:
    tree, inventory = _analyze('''
from builtins import exec as run_code
def run(code):
    exec(code)
    eval(code)
    __import__('json')
    run_code(code)
''')
    function = _function(tree, 'run')
    reasons = {item.reason for item in inventory.unproven(function)}
    assert {'dynamic_execution', 'dynamic_import'} <= reasons
    execution = [item for item in inventory.unproven(function) if item.reason == 'dynamic_execution']
    assert len(execution) == 3
    assert all(item.scope_id == inventory.scope_id_of(function) for item in execution)
    imports = [item for item in inventory.unproven(function) if item.reason == 'dynamic_import']
    assert len(imports) == 1
    assert imports[0].detail == '__import__(...)'


def test_real_script_import_call_is_visible() -> None:
    inventory = BindingInventory.from_path(SCRIPTS / 'rebuild_duckdb.py')
    imports = [item for item in inventory.unproven() if item.reason == 'dynamic_import']
    assert imports
    assert inventory.scope(imports[0].scope_id).kind in {'function', 'module'}
    assert imports[0].detail == '__import__(...)'


def test_vars_module_identity_vs_object_receiver() -> None:
    _tree, inventory = _analyze('''
import json as j
def writer(module, obj):
    alias = j
    vars(alias)['a'] = 1
    vars(obj)['b'] = 2
    vars(module)['e'] = 5
    getattr(alias, '__dict__')['c'] = 3
    getattr(obj, '__dict__')['d'] = 4
''')
    by_name = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert by_name['a'].namespace == 'module_mapping'
    assert by_name['a'].native is True
    assert by_name['a'].via_getattr is False
    assert by_name['b'].namespace == 'dynamic'
    assert by_name['b'].dynamic is True
    assert by_name['b'].native is False
    assert by_name['b'].unproven == 'unproven_object_namespace'
    assert by_name['e'].namespace == 'dynamic'
    assert by_name['c'].namespace == 'module_mapping'
    assert by_name['c'].via_getattr is True
    assert by_name['d'].namespace == 'dynamic'
    assert by_name['d'].via_getattr is True
    assert by_name['d'].unproven == 'unproven_object_namespace'


def test_dunder_builtins_mapping_and_attribute_writes() -> None:
    _tree, inventory = _analyze('''
__builtins__['len'] = None
__builtins__.sum = None
del __builtins__['max']
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert events['len'].namespace == 'builtins'
    assert events['len'].native is True
    assert events['sum'].namespace == 'builtins'
    assert events['sum'].kind == 'store'
    assert events['max'].namespace == 'builtins'
    assert events['max'].kind == 'delete'


def test_function_fast_locals_writes_are_unproven() -> None:
    tree, inventory = _analyze('''
def rewrite():
    locals()['x'] = 1
    vars()['y'] = 2
locals()['z'] = 3
''')
    function = _function(tree, 'rewrite')
    x = inventory.mutations(name='x')[0]
    assert x.namespace == 'locals'
    assert x.unproven == 'fast_locals_not_rebinding'
    assert x.affected_scope_id is None
    assert inventory.mutations(name='y')[0].unproven == 'fast_locals_not_rebinding'
    z = inventory.mutations(name='z')[0]
    assert z.namespace == 'locals'
    assert z.affected_scope_id == inventory.module_scope_id
    assert z.unproven is None
    assert {item.reason for item in inventory.unproven(function)} >= {
        'fast_locals_not_rebinding',
    }


def test_namespace_function_aliases_stay_native() -> None:
    tree, inventory = _analyze('''
import builtins
from builtins import globals as g
alias = globals
def rewrite():
    g()['x'] = 1
    alias()['y'] = 2
    builtins.globals()['z'] = 3
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('x', 'y', 'z'):
        assert events[name].namespace == 'globals'
        assert events[name].native is True
        assert events[name].affected_scope_id == inventory.module_scope_id
    assert inventory.mutations(owner=tree, namespace='globals')


def test_future_annotations_skip_annotation_side_effects() -> None:
    plain = 'cache = {}\nvalue: cache.pop("key")\n'
    postponed = 'from __future__ import annotations\ncache = {}\nvalue: cache.pop("key")\n'
    _plain_tree, plain_inventory = _analyze(plain)
    assert plain_inventory.mutations(name='key')
    assert plain_inventory.mutations(name='key')[0].kind == 'pop'
    _future_tree, future_inventory = _analyze(postponed)
    assert future_inventory.mutations(name='key') == ()


def test_try_star_and_type_params_have_explicit_scopes() -> None:
    tree, inventory = _analyze('''
try:
    pass
except* ValueError as star_error:
    pass
type Alias[T] = list[T]
def generic[U](value: U) -> U:
    return value
class Box[V]:
    pass
''')
    assert inventory.bindings('star_error')[0].kind == 'except'
    alias_event = inventory.bindings('Alias')[0]
    assert alias_event.kind == 'type_alias'
    type_scopes = set()
    for name in ('T', 'U', 'V'):
        event = inventory.bindings(name)[0]
        assert event.kind == 'type_param'
        scope = inventory.scope(event.scope_id)
        assert scope.kind == 'type_param'
        type_scopes.add(scope.scope_id)
    assert len(type_scopes) == 3
    generic = _function(tree, 'generic')
    assert inventory.bindings('value', owner=generic)[0].kind == 'param'

def test_shadowed_native_module_names_are_not_native() -> None:
    _tree, inventory = _analyze('''
builtins = {'str': None}
sys = {'modules': {}}
__builtins__ = {}
builtins['len'] = None
builtins.attr = None
sys.modules['re'] = None
__builtins__['sum'] = None
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('len', 'attr', 'sum'):
        assert events[name].namespace == 'dynamic'
        assert events[name].dynamic is True
        assert events[name].native is False
    assert events['re'].namespace == 'dynamic'
    assert events['re'].native is False
    assert inventory.mutations(namespace='builtins') == ()
    assert inventory.mutations(namespace='sys.modules') == ()
    _alias_tree, alias_inventory = _analyze('''
import json as builtins
builtins.loads = None
''')
    alias_event = alias_inventory.mutations(name='loads')[0]
    assert alias_event.namespace == 'module_attribute'
    assert alias_event.namespace != 'builtins'


def test_imported_builtin_name_after_rebind_is_not_dynamic() -> None:
    _tree, inventory = _analyze('''
from builtins import exec as run_code
run_code = 1
run_code('x')
import builtins
builtins.exec = 1
''')
    assert [item for item in inventory.unproven() if item.reason == 'dynamic_execution'] == []


def test_setattr_unknown_receiver_is_dynamic_and_tainted() -> None:
    _tree, inventory = _analyze('''
def rewrite(obj, name, payload):
    setattr(unknown, 'literal_name', payload)
    setattr(unknown, name, payload)
    setattr(obj, '__dict__', payload)
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    literal = events['literal_name']
    assert literal.namespace == 'dynamic'
    assert literal.dynamic is True
    assert literal.native is False
    assert literal.unproven == 'receiver_not_bound'
    dynamic_name = [m for m in inventory.mutations() if m.kind == 'setattr' and m.name is None][0]
    assert dynamic_name.namespace == 'dynamic'
    assert dynamic_name.dynamic is True
    assert dynamic_name.native is False
    assert dynamic_name.unproven == 'dynamic_attribute_name'
    object_dict = events['__dict__']
    assert object_dict.native is False
    assert object_dict.dynamic is False


def test_builtins_module_vars_and_getattr_dict_stay_builtins() -> None:
    _tree, inventory = _analyze('''
import builtins
vars(builtins)['len'] = 1
getattr(builtins, '__dict__')['sum'] = 2
builtins.__dict__['max'] = 3
vars(object_holder)['x'] = 4
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('len', 'sum', 'max'):
        assert events[name].namespace == 'builtins'
        assert events[name].native is True
    assert events['x'].namespace == 'dynamic'
    assert events['x'].dynamic is True
    assert events['x'].native is False
    assert {mutation.name for mutation in inventory.mutations(namespace='builtins')} >= {
        'len', 'sum', 'max',
    }


@pytest.mark.parametrize(
    'source',
    [
        'alias = exec\ndef exec(code):\n    pass\nalias("x")\n',
        'exec("x")\ndef exec(code):\n    pass\n',
        'import builtins as b\nb.exec("x")\n',
        'import builtins\ngetattr(builtins, "exec")("x")\n',
        'import builtins\nbuiltins.__dict__["exec"]("x")\n',
    ],
)
def test_builtin_alias_call_forms_are_dynamic(source: str) -> None:
    _tree, inventory = _analyze(source)
    assert [item.reason for item in inventory.unproven()].count('dynamic_execution') == 1


def test_monkey_patched_builtin_call_is_unproven() -> None:
    _tree, inventory = _analyze('''
import builtins
builtins.exec = lambda code: None
exec('x')
''')
    reasons = [item.reason for item in inventory.unproven()]
    assert 'monkey_patched_builtin' in reasons
    assert 'dynamic_execution' not in reasons


def test_class_locals_and_module_globals_dictionary_semantics() -> None:
    tree, inventory = _analyze('''
class Box:
    locals()['field'] = 1
    vars()['other'] = 2
globals()['re'] = None
''')
    box = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    field = inventory.mutations(name='field')[0]
    assert field.namespace == 'locals'
    assert field.unproven == 'class_locals_not_rebinding'
    assert field.affected_scope_id is None
    assert inventory.mutations(name='other')[0].unproven == 'class_locals_not_rebinding'
    assert {item.reason for item in inventory.unproven(box)} >= {
        'class_locals_not_rebinding',
    }
    global_write = inventory.mutations(name='re')[0]
    assert global_write.namespace == 'globals'
    assert global_write.affected_scope_id == inventory.module_scope_id


def test_mutation_order_is_unique_and_before_is_strict() -> None:
    tree, inventory = _analyze('''
def f():
    globals().update({'a': 1})
    globals()['b'] = 2
    (walrus := 3)
    return walrus
''')
    function = _function(tree, 'f')
    orders = [mutation.order for mutation in inventory.mutations()]
    assert len(orders) == len(set(orders))
    assert inventory.mutations(name='b')[0].order > inventory.mutations(name='a')[0].order
    named_expr = function.body[-2].value
    assert isinstance(named_expr, ast.NamedExpr)
    assert inventory.bindings('walrus', before=named_expr) == ()
    assert len(inventory.bindings('walrus', before=function.body[-1])) == 1


def test_before_rejects_foreign_and_position_inputs() -> None:
    tree, inventory = _analyze('x = 1\n')
    foreign = ast.parse('y = 2\n').body[0]
    with pytest.raises(BeforeUnsupported):
        inventory.bindings('x', before=foreign)
    with pytest.raises(BeforeUnsupported):
        inventory.bindings('x', before=(1, 0))
    target = tree.body[0].targets[0]
    assert inventory.bindings('x', before=target) == ()


def test_before_parameters_and_default_dispatch_are_stable() -> None:
    tree, inventory = _analyze('''
def f(flag=(seen := 1)):
    return flag
''')
    function = _function(tree, 'f')
    default = function.args.defaults[0]
    assert inventory.bindings('seen')
    assert inventory.bindings('seen', before=default) == ()
    assert len(inventory.bindings('seen', before=function.body[0])) == 1
    assert inventory.bindings('seen')[0].scope_id == inventory.module_scope_id

def test_order_local_alias_keeps_original_builtins_identity() -> None:
    _tree, inventory = _analyze('''
import builtins
alias = builtins
builtins = dict()
alias['len'] = 1
alias.exec = ghost
import sys
sys_alias = sys
sys = dict()
sys_alias.modules['re'] = None
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert events['len'].namespace == 'builtins'
    assert events['len'].native is True
    assert events['exec'].namespace == 'builtins'
    assert events['exec'].native is True
    assert events['re'].namespace == 'sys.modules'
    assert events['re'].native is True


def test_import_from_binds_object_not_module() -> None:
    _tree, inventory = _analyze('''
from builtins import globals as builtins
from builtins import exec as __builtins__
from json import dumps as d
builtins['len'] = 1
builtins.exec = ghost
__builtins__['sum'] = 2
d.attr = 1
from sys import modules as m
m['re'] = None
import sys as s
s.modules['os'] = None
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('len', 'exec', 'sum', 'attr'):
        assert events[name].namespace == 'dynamic'
        assert events[name].dynamic is True
        assert events[name].native is False
        assert events[name].unproven in {
            'from_import_not_module', 'unproven_builtins_shadowed',
        }
    assert events['re'].namespace == 'sys.modules'
    assert events['re'].native is True
    assert events['os'].namespace == 'sys.modules'
    assert events['os'].native is True


def test_conditional_bindings_and_native_import_are_unproven() -> None:
    tree, inventory = _analyze('''
def use(flag, custom):
    if flag:
        exec = custom
    exec('code')
''')
    function = _function(tree, 'use')
    conditional = inventory.conditional_bindings('exec', owner=function)
    assert len(conditional) == 1
    assert conditional[0].conditional is True
    reasons = {item.reason for item in inventory.unproven(function)}
    assert 'conditional_binding_unresolved' in reasons


def test_conditional_native_import_and_mutation_flags() -> None:
    tree, inventory = _analyze('''
def use(flag):
    if flag:
        import builtins
        globals()['x'] = 1
    builtins.exec('code')
''')
    function = _function(tree, 'use')
    assert inventory.bindings('builtins', owner=function)[0].conditional is True
    assert inventory.mutations(name='x')[0].conditional is True
    assert 'conditional_binding_unresolved' in {
        item.reason for item in inventory.unproven(function)
    }


def test_literal_true_branch_uses_bounded_rule() -> None:
    _tree, inventory = _analyze('''
if True:
    value = 1
if False:
    other = 2
''')
    assert inventory.bindings('value')[0].conditional is False
    assert inventory.bindings('other') == ()

def test_boolop_short_circuit_propagates_conditional() -> None:
    tree, inventory = _analyze('''
def use(flag, custom):
    flag and (exec := custom)
    exec('code')
    flag or (other := 1)
''')
    function = _function(tree, 'use')
    assert inventory.conditional_bindings('exec', owner=function)[0].conditional is True
    assert inventory.conditional_bindings('other', owner=function)[0].conditional is True
    assert 'conditional_binding_unresolved' in {
        item.reason for item in inventory.unproven(function)
    }


def test_boolop_literal_truth_bounds_short_circuit() -> None:
    _tree, inventory = _analyze('''
True and (known := 1)
False and (skipped := 2)
False or (taken := 3)
''')
    assert inventory.bindings('known')[0].conditional is False
    assert inventory.bindings('skipped') == ()
    assert inventory.bindings('taken')[0].conditional is False


def test_conditional_alias_receiver_mutation_is_unproven() -> None:
    _tree, inventory = _analyze('''
import builtins
def use(flag):
    if flag:
        alias = builtins
    alias.exec = ghost
    alias['len'] = 1
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('exec', 'len'):
        assert events[name].namespace == 'dynamic'
        assert events[name].dynamic is True
        assert events[name].native is False
        assert events[name].conditional is True
        assert events[name].unproven == 'conditional_binding_unresolved'


def test_unknown_alias_rhs_is_not_a_module_object() -> None:
    _tree, inventory = _analyze('''
def use(holder):
    alias = holder['builtins']
    alias['len'] = 1
    other = get_module()
    other.exec = ghost
''')
    alias_events = inventory.mutations(name='len')
    assert alias_events[0].namespace == 'dynamic'
    assert alias_events[0].dynamic is True
    assert alias_events[0].native is False
    assert alias_events[0].unproven == 'unproven_alias_expression'
    other_events = inventory.mutations(name='exec')
    assert other_events[0].namespace == 'dynamic'
    assert other_events[0].native is False
    assert other_events[0].unproven == 'unproven_alias_expression'


def test_before_accepts_registered_stored_targets() -> None:
    tree, inventory = _analyze('''
obj.field = 1
value = 2
''')
    attribute_target = tree.body[0].targets[0]
    assert inventory.mutations(before=attribute_target) == ()
    assert len(inventory.mutations(before=tree.body[1])) == 1
    name_target = tree.body[1].targets[0]
    assert inventory.bindings('value', before=name_target) == ()
    assert len(inventory.bindings('value', before=tree.body[1])) == 0

def test_conditional_expression_alias_is_never_native() -> None:
    _tree, inventory = _analyze('''
import builtins
def use(flag, other):
    first = flag and builtins
    first.exec = ghost
    second = builtins if flag else 0
    second['len'] = 1
    third = builtins or other
    third.attr = 2
    if flag:
        zero = 0
    zero.via_conditional = 3
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('exec', 'len', 'attr'):
        assert events[name].namespace == 'dynamic'
        assert events[name].dynamic is True
        assert events[name].native is False
        assert events[name].conditional is True
        assert events[name].unproven == 'unproven_alias_expression'
    conditional = events['via_conditional']
    assert conditional.namespace == 'dynamic'
    assert conditional.native is False
    assert conditional.conditional is True
    assert conditional.unproven == 'conditional_binding_unresolved'


def test_unknown_wrapped_alias_rhs_stays_dynamic() -> None:
    _tree, inventory = _analyze('''
def use(holder, flag):
    alias = holder['builtins'] if flag else get_module()
    alias['len'] = 1
    other = get_module()
    other.exec = ghost
''')
    alias = inventory.mutations(name='len')[0]
    assert alias.namespace == 'dynamic'
    assert alias.dynamic is True
    assert alias.native is False
    assert alias.conditional is True
    assert alias.unproven == 'unproven_alias_expression'
    other = inventory.mutations(name='exec')[0]
    assert other.namespace == 'dynamic'
    assert other.native is False
    assert other.conditional is False
    assert other.unproven == 'unproven_alias_expression'


def test_literal_collection_alias_is_not_fake_module() -> None:
    _tree, inventory = _analyze('''
registry_alias = {}
registry_alias['x'] = 1
scalar = 0
scalar.attr = 2
''')
    collection = inventory.mutations(name='x')[0]
    assert collection.namespace == 'module_mapping'
    assert collection.native is False
    assert collection.receiver_kind == 'literal_collection'
    assert collection.namespace != 'module_attribute'
    scalar = inventory.mutations(name='attr')[0]
    assert scalar.namespace == 'dynamic'
    assert scalar.native is False
    assert scalar.unproven == 'unproven_alias_object'


def test_boolop_literal_truth_skips_unreached_rhs() -> None:
    _tree, inventory = _analyze('''
False and (skipped := 1)
True or (also_skipped := 2)
True and (taken := 3)
False or (also_taken := 4)
builtin_alias = True and builtins
builtin_alias.exec = ghost
''')
    assert inventory.bindings('skipped') == ()
    assert inventory.bindings('also_skipped') == ()
    assert inventory.bindings('taken')[0].conditional is False
    assert inventory.bindings('also_taken')[0].conditional is False
    alias_event = inventory.mutations(name='exec')[0]
    assert alias_event.namespace == 'dynamic'
    assert alias_event.native is False
    assert alias_event.conditional is True
    assert alias_event.unproven == 'unproven_alias_expression'


def test_sys_alias_identity_matches_direct_sys() -> None:
    _tree, inventory = _analyze('''
import sys
sys.direct = 1
alias = sys
alias.via_alias = 2
sys.modules['os'] = None
alias.modules['re'] = None
m = sys.modules
m['json'] = None
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    direct = events['direct']
    via_alias = events['via_alias']
    assert direct.namespace == via_alias.namespace == 'module_attribute'
    assert direct.native is True and via_alias.native is True
    assert events['os'].namespace == 'sys.modules'
    assert events['re'].namespace == 'sys.modules'
    assert events['json'].namespace == 'sys.modules'
    assert events['re'].native is True
    assert events['re'].unproven is None

def test_conditional_wrapper_paths_keep_conditional_unproven() -> None:
    _tree, inventory = _analyze('''
import builtins
class Holder:
    pass
def use(flag):
    aliases = Holder()
    if flag:
        alias = builtins
    vars(alias)['x'] = 1
    getattr(alias, '__dict__')['y'] = 2
    alias.__dict__['w'] = 3
    alias.modules['z'] = 4
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('x', 'y', 'w', 'z'):
        assert events[name].namespace == 'dynamic'
        assert events[name].native is False
        assert events[name].conditional is True
        assert events[name].unproven is not None
    assert events['z'].namespace != 'sys.modules'


def test_ordinary_attribute_cannot_borrow_module_identity() -> None:
    _tree, inventory = _analyze('''
import sys
import json
import builtins
slist = sys.path
slist.modules['x'] = 1
fn = builtins.max
fn.exec = ghost
d = json.dumps
d.attr = 1
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert events['x'].namespace == 'dynamic'
    assert events['x'].namespace != 'sys.modules'
    for name in ('exec', 'attr'):
        assert events[name].namespace == 'dynamic'
        assert events[name].native is False
        assert events[name].unproven is not None


def test_receiver_kind_distinguishes_literal_and_native_mapping() -> None:
    _tree, inventory = _analyze('''
import json
import sys
registry = {}
registry['x'] = 1
json.__dict__['y'] = 2
sys.modules['z'] = None
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert events['x'].receiver_kind == 'literal_collection'
    assert events['x'].source_kind == 'literal'
    assert events['y'].receiver_kind == 'native_namespace'
    assert events['y'].source_kind == 'json.__dict__'
    assert events['z'].receiver_kind == 'native_namespace'
    assert events['z'].source_kind == 'sys.modules'


def test_chained_boolop_literal_truth_skips_unreachable_binding() -> None:
    _tree, inventory = _analyze('''
True and False and (n := builtins)
False or True or (m := 1)
flag and False and (p := builtins)
True and (k := builtins)
k.exec = ghost
''')
    assert inventory.bindings('n') == ()
    assert inventory.bindings('m') == ()
    assert inventory.bindings('p') == ()
    assert inventory.bindings('k')[0].conditional is False
    alias = inventory.mutations(name='exec')[0]
    assert alias.namespace == 'dynamic'
    assert alias.native is False
    assert alias.conditional is True
    assert alias.unproven == 'unproven_alias_expression'

def test_mapping_call_propagates_receiver_provenance() -> None:
    _tree, inventory = _analyze('''
import json
import sys
registry = {}
registry.update({'a': 1})
json.__dict__.update({'b': 2})
sys.modules.update({'c': None})
getattr(json, '__dict__').update({'d': 3})
def use(flag):
    if flag:
        holder = json
    holder.__dict__.update({'e': 4})
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert events['a'].receiver_kind == 'literal_collection'
    assert events['a'].native is False
    assert events['a'].conditional is False
    assert events['b'].receiver_kind == 'native_namespace'
    assert events['b'].source_kind == 'json.__dict__'
    assert events['b'].native is True
    assert events['c'].receiver_kind == 'native_namespace'
    assert events['c'].source_kind == 'sys.modules'
    assert events['d'].via_getattr is True
    assert events['d'].source_kind == 'json.__dict__'
    assert events['e'].conditional is True
    assert events['e'].native is False
    assert events['e'].unproven is not None


def test_destructured_containers_are_not_literal_collection() -> None:
    _tree, inventory = _analyze('''
def make_object():
    return object()
single, = (make_object(),)
single.attr = 1
first, second = (make_object(), {})
first.attr2 = 2
second.attr3 = 3
plain = {}
plain['x'] = 1
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('attr', 'attr2', 'attr3'):
        assert events[name].namespace == 'dynamic'
        assert events[name].native is False
        assert events[name].unproven == 'unproven_destructured_value'
    assert events['x'].receiver_kind == 'literal_collection'
    assert events['x'].native is False


def test_import_module_attr_vs_literal_object_attr() -> None:
    _tree, inventory = _analyze('''
import json
json.dumps = None
registry = {}
registry.attr = 1
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    assert events['dumps'].receiver_kind == 'import_module'
    assert events['dumps'].source_kind == 'json'
    assert events['dumps'].native is True
    assert events['attr'].receiver_kind == 'literal_collection'
    assert events['attr'].native is False


def test_conditional_binding_without_value_and_delete_are_unproven() -> None:
    _tree, inventory = _analyze('''
def use(flag, items):
    for item in items:
        pass
    item.loop_attr = 1
    with open('x') as handle:
        pass
    handle.with_attr = 2
victim = {}
del victim
victim.deleted_attr = 3
''')
    events = {mutation.name: mutation for mutation in inventory.mutations() if mutation.name}
    for name in ('loop_attr', 'with_attr'):
        assert events[name].namespace == 'dynamic'
        assert events[name].native is False
        assert events[name].conditional is True
        assert events[name].unproven is not None
    deleted = events['deleted_attr']
    assert deleted.namespace == 'dynamic'
    assert deleted.native is False
    assert deleted.unproven == 'unproven_deleted_name'


def test_receiver_kind_contract_is_documented() -> None:
    import scripts._sql_ast_bindings as module
    assert 'Receiver/source kinds' in module.__doc__
    assert 'native=True' in module.__doc__
    assert 'literal_collection' in module.__doc__
    assert 'import_module' in module.__doc__
    from scripts._sql_ast_bindings import BindingEvent, NamespaceMutation
    assert BindingEvent.__dataclass_fields__['simple_target'].default is False
    assert NamespaceMutation.__dataclass_fields__['receiver_kind'].default == 'unknown'
    assert NamespaceMutation.__dataclass_fields__['source_kind'].default is None


def test_sequence_mutation_inventory_preserves_receiver_and_signature() -> None:
    '''Sequence mutators are facts, never a claim about receiver permissions.'''
    tree, inventory = _analyze('''
rows = [1]
rows.append(2)
rows.extend([3])
rows.insert(0, 4)
rows.remove(2)
rows.reverse()
rows.sort()
rows.pop(0)
rows.clear()
''')
    events = inventory.mutations(owner=tree)
    assert {event.kind for event in events} == {
        'append', 'extend', 'insert', 'remove', 'reverse', 'sort', 'pop', 'clear'
    }
    assert all(event.native is False for event in events)
    assert all(event.unproven is None for event in events)
    assert all(event.name is None for event in events)

    _tree, unknown_inventory = _analyze('get_holder().insert(0, value)')
    unknown = unknown_inventory.mutations()[0]
    assert unknown.kind == 'insert'
    assert unknown.native is False
    assert unknown.dynamic is True
    assert unknown.unproven is not None

    _tree, malformed_inventory = _analyze('rows = [1]\nrows.insert(0)')
    malformed = malformed_inventory.mutations()[0]
    assert malformed.kind == 'insert'
    assert malformed.unproven == 'unsupported_sequence_call_signature'
