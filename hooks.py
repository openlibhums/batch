from django.template.loader import render_to_string


def nav_hook(context):
    return render_to_string("batch/nav.html", {"request": context.get("request")})
