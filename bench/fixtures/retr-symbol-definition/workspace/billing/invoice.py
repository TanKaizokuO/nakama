from billing.tax import compute_tax


def total(amount):
    return amount + compute_tax(amount)
