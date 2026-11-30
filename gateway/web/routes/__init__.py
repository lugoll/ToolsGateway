"""Page handlers, one module per area of the UI."""
from . import account, accounts, admin, connections, dashboard, oauth

routes = [*account.routes, *accounts.routes, *dashboard.routes, *connections.routes, *admin.routes, *oauth.routes]
