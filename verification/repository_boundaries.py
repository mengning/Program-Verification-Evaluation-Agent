"""Propose input boundaries that can matter even on an already covered path."""
import re


def fractional_operands(flag, description, docs):
    label = description.split('\n', 1)[0]
    declared = re.search(
        r'\b(?:float|decimal|fractional|(?:scale|scaling) (?:factor|ratio))\b', label, re.I)
    examples = re.findall(r'(?<![\w-])' + re.escape(flag) + r'(?:\s+|=)([+-]?\d+\.\d+)\b',
                          '\n'.join(docs.values()))
    if not (declared or examples):
        return []
    return list(dict.fromkeys([*examples[:4], '0.25', '0.49', '0.5', '0.51', '1.5']))


def digit_and_text_boundaries(options):
    rows = []
    for label, space in (('no-break space', '\u00a0'), ('em space', '\u2003'),
                         ('ideographic space', '\u3000')):
        plain = '   \n\tbuild\n      \n done\n'
        unicode = f'{space * 3}\n\tbuild\n{space * 6}\n done\n'
        rows.append({'name': f'Whitespace boundary: {label}', 'category': 'Unicode whitespace',
                     'steps': [{'argv': [], 'stdin': plain}, {'argv': [], 'stdin': unicode}],
                     '_provenance': {'kind': 'generated', 'input_family': 'Unicode whitespace',
                                     'semantic_facet': label}})

    for flag, operands in options.items():
        # Require a previously documented fractional operand.
        decimals = [operand[0] for operand in operands if len(operand) == 1
                    and re.fullmatch(r'[+-]?\d+\.\d+', operand[0])]
        if not decimals:
            continue
        values = list(dict.fromkeys([*decimals[:2], '0.5', '1.5']))
        data = 'x\n xy\n  xyz\n\n\txxx\n    zzz\n'
        for factor in values:
            name = f'{flag} fractional operand {factor}'
            rows.append({'name': name[:100], 'category': f'Fractional operand {flag}'[:60],
                         'argv': [flag, factor], 'stdin': data,
                         '_provenance': {'kind': 'generated', 'input_family': 'fractional operand',
                                         'semantic_facet': name}})
    return rows
