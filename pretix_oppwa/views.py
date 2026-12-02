import logging
import re
import requests
import urllib.parse
from django.contrib import messages
from django.core import signing
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _  # NoQA
from django.views import View
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import TemplateView
from pretix.base.models import Order, OrderPayment
from pretix.base.payment import PaymentException
from pretix.multidomain.urlreverse import build_absolute_uri, eventreverse

logger = logging.getLogger(__name__)


class OPPWAOrderView:
    def dispatch(self, request, *args, **kwargs):
        url = request.resolver_match
        try:
            self.order = request.event.orders.get_with_secret_check(
                code=kwargs["order"], received_secret=kwargs["hash"], tag=f"{url.namespace}:{url.url_name}"
            )
        except Order.DoesNotExist:
            raise Http404("")
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def pprov(self):
        return self.payment.payment_provider

    @property
    def payment(self):
        return get_object_or_404(
            self.order.payments,
            pk=self.kwargs["payment"],
            provider__istartswith=self.kwargs["payment_provider"],
        )

    def _redirect_to_order(self):
        return redirect(
            eventreverse(
                self.request.event,
                "presale:event.order",
                kwargs={"order": self.order.code, "secret": self.order.secret},
            )
            + ("?paid=yes" if self.order.status == Order.STATUS_PAID else "")
        )


@method_decorator(xframe_options_exempt, "dispatch")
class PayView(OPPWAOrderView, TemplateView):
    template_name = ""

    def dispatch(self, request, *args, **kwargs):
        self.request.pci_dss_payment_page = True
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        if self.payment.state not in [
            OrderPayment.PAYMENT_STATE_CREATED,
            OrderPayment.PAYMENT_STATE_PENDING,
        ]:
            return self._redirect_to_order()
        else:
            ctx = self.get_context_data()
            if ctx["checkouturl"] != "fail":
                r = render(request, "pretix_oppwa/pay.html", ctx)
                return r
            else:
                return self._redirect_to_order()

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ident = self.pprov.identifier.split("_")[0]
        try:
            ctx["checkouturl"] = self.pprov.create_checkout(self.payment)
        except PaymentException:
            ctx["checkouturl"] = "fail"
            messages.error(
                self.request,
                _(
                    "We had trouble communicating with the payment service. Please try again and get in touch with us if "
                    "this problem persists."
                ),
            )
        ctx["order"] = self.order
        ctx["payment"] = self.payment
        ctx["brands"] = self.pprov.get_brands()
        ctx["returnurl"] = build_absolute_uri(
            self.request.event,
            "plugins:pretix_{}:return".format(ident),
            kwargs={
                "order": self.payment.order.code,
                "payment": self.payment.pk,
                "hash": self.payment.order.tagged_secret("plugins:pretix_{}:return".format(ident)),
                "payment_provider": ident,
            },
        )
        ctx["ident"] = ident
        ctx["entityId"] = self.pprov.get_entity_id(self.request.event.testmode)
        if self.pprov.type == "meta" and self.pprov.get_setting(
            "method_GOOGLEPAY_merchantId"
        ):  # == scheme
            ctx["googlepay_merchant_id"] = self.pprov.get_setting(
                "method_GOOGLEPAY_merchantId"
            )
        ctx["additional_head"] = self.pprov.additional_head or ""
        return ctx


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(xframe_options_exempt, "dispatch")
class ReturnView(OPPWAOrderView, View):
    viewsource = "return_view"

    def get(self, request, *args, **kwargs):
        path = request.GET.get("resourcePath")
        valid_regex = re.compile("^/v[0-9]+/checkouts/[a-zA-Z0-9.-]+/payment$")

        if not path or not valid_regex.match(path):
            logger.error(f"Illegal resourcePath: {path}")
            messages.error(
                self.request,
                _(
                    "Sorry, we could not validate the payment result. Please try again or "
                    "contact the event organizer to check if your payment was successful."
                ),
            )
            return self._redirect_to_order()

        s = self.pprov._init_api(self.payment.order.testmode)

        try:
            r = s.get(
                "{}{}?entityId={}".format(
                    self.pprov.get_endpoint_url(self.payment.order.testmode),
                    path,
                    self.pprov.get_entity_id(self.payment.order.testmode),
                )
            )
        except requests.exceptions.RequestException:
            logger.exception("Could not contact Hobex")
            messages.error(
                self.request,
                _(
                    "Sorry, we could not validate the payment result. Please try again or "
                    "contact the event organizer to check if your payment was successful."
                ),
            )
            return self._redirect_to_order()

        d = r.json()
        expected_id = self.pprov.get_merchant_transaction_id(self.payment)
        tx_id = d.get('merchantTransactionId')

        if tx_id != expected_id:
            if tx_id is None:
                self.payment.info_data = r.json()
                self.payment.save(update_fields=["info"])
                logger.error(f"Received redirect without merchantTransactionId {expected_id}")
            else:
                logger.error(f"Merchant transaction mismatch on {expected_id}: {d!r}")

            messages.error(
                self.request,
                _(
                    "Sorry, we could not validate the payment result. Please try again or "
                    "contact the event organizer to check if your payment was successful."
                ),
            )
            return self._redirect_to_order()

        try:
            self.pprov.process_result(self.payment, r.json(), self.viewsource)
        except PaymentException as e:
            logger.exception("Could not process payment")
            messages.error(self.request, str(e))

        return self._redirect_to_order()


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(xframe_options_exempt, "dispatch")
class NotifyView(ReturnView, OPPWAOrderView, View):
    viewsource = "notify_view"


@xframe_options_exempt
def redirect_view(request, *args, **kwargs):
    try:
        data = signing.loads(request.GET.get("data", ""), salt="plugins:oppwa:redirect:safe-redirect-data")
    except signing.BadSignature:
        return HttpResponseBadRequest("Invalid parameter")

    ident = kwargs.get("payment_provider", "oppwa")
    if "go" in request.GET:
        if "session" in data:
            for k, v in data["session"].items():
                if k.startswith("payment_{}_".format(ident)):
                    request.session[k] = v
        return redirect(data["url"])
    else:
        params = request.GET.copy()
        params["go"] = "1"
        r = render(
            request,
            "pretix_oppwa/redirect.html",
            {
                "url": build_absolute_uri(
                    request.event,
                    "plugins:pretix_{}:redirect".format(ident),
                    kwargs={
                        "payment_provider": ident,
                    }
                )
                + "?"
                + urllib.parse.urlencode(params),
            },
        )
        r._csp_ignore = True
        return r
